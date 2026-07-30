"""Per-session dedup mechanism for system[] chunks, tools[] versions,
and the append-only message log. See
docs/superpowers/specs/2026-07-19-raw-data-dedup-design.md."""
from __future__ import annotations

from psycopg.types.json import Jsonb

import hashing


def upsert_system_chunks(cur, session_id: str, raw_id: int, system_chunks: list) -> None:
    """system_chunks: list of already KEEP/NICE-trimmed {"type", "text"}
    dicts (see models.parse_record), one per position in the original
    system[] array -- position IS the identity (chunk_slot), per the
    design's Edge Cases. For each: reuse the value row if this exact
    content was already seen at this slot for this session, otherwise
    insert a new one; always record a per-turn ref."""
    for slot, chunk in enumerate(system_chunks):
        h = hashing.content_hash(chunk)
        cur.execute(
            """
            insert into session_system_chunks
              (session_id, chunk_slot, content_hash, content, first_seen_raw_id)
            values (%s, %s, %s, %s, %s)
            on conflict (session_id, chunk_slot, content_hash) do nothing
            """,
            (session_id, slot, h, Jsonb(chunk), raw_id),
        )
        cur.execute(
            """
            insert into raw_data_system_refs (raw_id, session_id, chunk_slot, content_hash)
            values (%s, %s, %s, %s)
            on conflict (raw_id, chunk_slot) do nothing
            """,
            (raw_id, session_id, slot, h),
        )


def upsert_tool_versions(cur, session_id: str, raw_id: int, tools: list) -> None:
    """tools: list of already-trimmed {"name", "description"} dicts.
    Identity is `name`, not array position -- tools are documented to be
    reorderable between turns without semantic change."""
    for tool in tools:
        name = tool.get("name")
        if not name:
            continue
        h = hashing.content_hash(tool)
        cur.execute(
            """
            insert into session_tool_versions
              (session_id, tool_name, content_hash, content, first_seen_raw_id)
            values (%s, %s, %s, %s, %s)
            on conflict (session_id, tool_name, content_hash) do nothing
            """,
            (session_id, name, h, Jsonb(tool), raw_id),
        )
        cur.execute(
            """
            insert into raw_data_tool_refs (raw_id, session_id, tool_name, content_hash)
            values (%s, %s, %s, %s)
            on conflict (raw_id, tool_name) do nothing
            """,
            (raw_id, session_id, name, h),
        )


def _is_client_normalization_of(stored_msg, incoming_msg) -> bool:
    """True when `incoming_msg` is the same assistant message as `stored_msg`,
    differing only by optional tool-call parameters the client fills in with
    their defaults when it replays history.

    Why this exists: we store the assistant's message from the RESPONSE stream,
    where the model emits only the tool parameters it actually set. The client
    then replays that same message on the next turn with omitted optional
    parameters filled in -- e.g. an Edit tool_use stored as
    {file_path, old_string, new_string} comes back as
    {file_path, old_string, new_string, replace_all: False}.

    One extra key changes the hash, so the prefix match stops at the last
    stored position and the turn is declared diverged. Worse, the log then
    stops growing, so EVERY later turn in that session diverges too -- a
    permanent cascade from a single filled-in default.

    Only additive differences count. A changed value, a different tool, a
    different block count or any non-tool_use change is real divergence and
    must still be reported as such."""
    if not isinstance(stored_msg, dict) or not isinstance(incoming_msg, dict):
        return False
    if stored_msg.get("role") != incoming_msg.get("role"):
        return False
    sb, ib = stored_msg.get("content"), incoming_msg.get("content")
    if not isinstance(sb, list) or not isinstance(ib, list) or len(sb) != len(ib):
        return False

    saw_difference = False
    for s, i in zip(sb, ib):
        if s == i:
            continue
        if not (isinstance(s, dict) and isinstance(i, dict)):
            return False
        if s.get("type") != "tool_use" or i.get("type") != "tool_use":
            return False
        if s.get("id") != i.get("id") or s.get("name") != i.get("name"):
            return False
        si, ii = s.get("input"), i.get("input")
        if not (isinstance(si, dict) and isinstance(ii, dict)):
            return False
        # incoming must be a strict superset with identical shared values
        if not (set(si) <= set(ii)) or any(si[k] != ii[k] for k in si):
            return False
        # everything else about the block must be unchanged
        if {k: v for k, v in s.items() if k != "input"} != {k: v for k, v in i.items() if k != "input"}:
            return False
        saw_difference = True
    return saw_difference


# Instructions Claude Code appends to a copy of the conversation when it makes
# a side-channel call (e.g. the status line's "what is it doing right now"
# summary). Such a call carries the same session and agent headers and the same
# history, but with an extra instruction block glued onto the last user
# message. If that polluted copy lands in the append-only log first, every
# subsequent REAL turn sends the clean version, mismatches, and diverges --
# 173 of 200 sampled unrecoverable turns had exactly this shape.
#
# Matching on the prose is not elegant, but it is the only signal present:
# these requests are otherwise indistinguishable from real turns (same path,
# same headers, and on historical records request_meta is empty). If Anthropic
# reword it, this degrades to today's behaviour -- divergence -- rather than
# to anything worse. Add new markers here as they are observed.
SIDE_CHANNEL_MARKERS = (
    # Status-line summary ("what is it doing right now").
    "Describe your most recent action in 3-5 words",
    # Next-message autocomplete. Same shape as the summary call: a single-block
    # user message appended to the real conversation, second-to-last in the log,
    # followed by the model's guess. Neither belongs in the transcript.
    "[SUGGESTION MODE:",
)


def is_side_channel_call(messages: list) -> bool:
    """True when this request is one of Claude Code's side-channel calls --
    it resends the real conversation with an instruction appended to the last
    user message, to get something like the status line's activity summary.

    Such a call must NOT enter the append-only log at all: both halves of it
    are wrong for the log. Its REQUEST carries an extra instruction block, and
    its RESPONSE is a 3-5 word summary that would occupy the position where the
    turn's real assistant message belongs. Repairing after the fact only ever
    fixed the request half -- the summary response stayed and kept the session
    diverged (91 of 200 sampled turns had a stored 1-block summary where the
    real turn has thinking + tool_use + text).

    Same treatment as a count_tokens call (review finding C1): it carries the
    session and agent headers and a messages[] body, but is not a real
    conversation turn, so it is stored inline and skipped by the dedup
    pipeline."""
    if not messages:
        return False
    last = messages[-1]
    if not isinstance(last, dict) or last.get("role") != "user":
        return False
    blocks = last.get("content")
    if not isinstance(blocks, list) or not blocks:
        return False
    tail = blocks[-1]
    if not isinstance(tail, dict) or tail.get("type") != "text":
        return False
    text = tail.get("text") or ""
    return any(m in text for m in SIDE_CHANNEL_MARKERS)


def _is_side_channel_pollution_of(stored_msg, incoming_msg) -> bool:
    """True when `stored_msg` is `incoming_msg` plus trailing side-channel
    instruction text blocks -- i.e. what we stored is a polluted copy and the
    incoming clean version is the canonical one."""
    if not isinstance(stored_msg, dict) or not isinstance(incoming_msg, dict):
        return False
    if stored_msg.get("role") != incoming_msg.get("role"):
        return False
    sb, ib = stored_msg.get("content"), incoming_msg.get("content")
    if not isinstance(sb, list) or not isinstance(ib, list) or len(sb) <= len(ib):
        return False
    if any(sb[k] != ib[k] for k in range(len(ib))):
        return False          # the shared prefix must be identical
    extra = sb[len(ib):]
    return all(
        isinstance(b, dict) and b.get("type") == "text"
        and any(m in (b.get("text") or "") for m in SIDE_CHANNEL_MARKERS)
        for b in extra
    )


def _try_repair_position(cur, session_id, agent_id, position, incoming_msg, incoming_hash) -> bool:
    """Rewrite one stored message to the client's canonical form so the session
    stops diverging from here on.

    Two benign causes are repaired, and only these two:
      * the client filled in optional tool parameters it had omitted (additive)
      * we stored a side-channel copy carrying an injected instruction
        (subtractive)

    In both cases the incoming version is authoritative precisely because it is
    the one every FUTURE turn resends -- keeping ours would make the mismatch
    recur forever. Anything else is real divergence and must not be repaired
    away."""
    cur.execute(
        "select content from session_messages "
        "where session_id=%s and coalesce(agent_id,'')=coalesce(%s,'') and position=%s",
        (session_id, agent_id, position),
    )
    row = cur.fetchone()
    if not row:
        return False
    stored_msg = row[0]
    if not (_is_client_normalization_of(stored_msg, incoming_msg)
            or _is_side_channel_pollution_of(stored_msg, incoming_msg)):
        return False
    cur.execute(
        "update session_messages set content=%s, content_hash=%s "
        "where session_id=%s and coalesce(agent_id,'')=coalesce(%s,'') and position=%s",
        (Jsonb(incoming_msg), incoming_hash, session_id, agent_id, position),
    )
    return True


def append_messages(cur, session_id: str, agent_id, raw_id: int, incoming_messages: list):
    """incoming_messages: this turn's full resent history, already
    KEEP/NICE-trimmed (see models.parse_record). Finds the longest
    prefix of `incoming_messages` that matches what's already stored
    for this session (by content hash, in position order), appends
    whatever's new beyond that point, and returns
    (last_matched_or_appended_position, divergence_detected).

    divergence_detected is True when the match stops short WITHIN the
    overlapping range -- i.e. some position both `stored` and
    `incoming_messages` actually cover disagrees (e.g. a /compact
    replaced the history wholesale). This is deliberately NOT the same
    as "incoming is shorter than stored": a redelivery-repair call (see
    store.py's dedup_complete gating) legitimately resends only the
    REQUEST-side history, which is one message shorter than what's
    already stored once a prior attempt's response was committed --
    that must NOT be flagged as divergence, or every repair would
    falsely null out the turn's positions. Divergence is real only when
    the match stops before the end of *both* lists it could have
    reached. When True, the caller must NOT treat the returned position
    (None) as usable for reconstruction; this turn's messages should be
    stored degraded/inline instead (see store.py) rather than
    corrupting this append-only log."""
    cur.execute(
        # Scoped by agent, not just session. One session_id covers many
        # independent conversations (sub-agents inherit the session header),
        # so an unscoped read compares this agent's history against a
        # DIFFERENT conversation's -- guaranteeing a position-0 mismatch that
        # gets misread as "history divergence". coalesce() because NULL means
        # main thread, and NULL = NULL is never true in SQL.
        "select position, content_hash from session_messages "
        "where session_id=%s and coalesce(agent_id,'') = coalesce(%s,'') order by position",
        (session_id, agent_id),
    )
    stored = cur.fetchall()

    incoming_hashes = [hashing.content_hash(m) for m in incoming_messages]

    match_len = 0
    for i in range(min(len(stored), len(incoming_hashes))):
        if stored[i][1] == incoming_hashes[i]:
            match_len += 1
            continue
        # A mismatch is not necessarily divergence. Two benign causes are
        # repairable in place (see _try_repair_position); anything else really
        # is a rewritten history and must stop the match here.
        #
        # Repair is attempted at ANY position, not just the last stored one.
        # Side-channel pollution lands mid-history -- in the sampled data the
        # break was typically several messages back, not at the tail -- so a
        # tail-only repair would leave exactly the case this exists to fix.
        if _try_repair_position(cur, session_id, agent_id, stored[i][0],
                                incoming_messages[i], incoming_hashes[i]):
            match_len += 1
            continue
        break

    if match_len < len(stored) and match_len < len(incoming_hashes):
        return None, True

    if not incoming_messages:
        return (stored[-1][0] if stored else None), False

    next_position = stored[-1][0] + 1 if stored else 0
    last_position = stored[match_len - 1][0] if match_len > 0 else None
    for i in range(match_len, len(incoming_messages)):
        msg = incoming_messages[i]
        # `last_position` advances unconditionally here, regardless of
        # whether the INSERT below actually wrote a new row or the
        # `on conflict ... do nothing` silently no-opped it. That's only
        # safe because Task 8's per-session advisory lock guarantees no
        # other turn for this session can be racing this same
        # read-modify-write concurrently -- the lock is the actual
        # correctness guarantee, not this function's own bookkeeping.
        # Do not weaken/remove the lock without revisiting this.
        cur.execute(
            """
            insert into session_messages (session_id, agent_id, position, role, content, content_hash, first_seen_raw_id)
            values (%s, %s, %s, %s, %s, %s, %s)
            on conflict (session_id, coalesce(agent_id,''), position) do nothing
            """,
            (session_id, agent_id, next_position, msg.get("role"), Jsonb(msg), incoming_hashes[i], raw_id),
        )
        last_position = next_position
        next_position += 1

    return last_position, False


def append_response_message(cur, session_id: str, agent_id, raw_id: int, history_upto_pos, response_content: list) -> int:
    """Appends the turn's own response as the next message
    (role=assistant), using the response itself as the source of truth
    rather than waiting for a hypothetical next turn to resend it."""
    position = (history_upto_pos + 1) if history_upto_pos is not None else 0
    msg = {"role": "assistant", "content": response_content}
    h = hashing.content_hash(msg)
    cur.execute(
        """
        insert into session_messages (session_id, agent_id, position, role, content, content_hash, first_seen_raw_id)
        values (%s, %s, %s, %s, %s, %s, %s)
        on conflict (session_id, coalesce(agent_id,''), position) do nothing
        """,
        (session_id, agent_id, position, "assistant", Jsonb(msg), h, raw_id),
    )
    return position


def run_dedup_for_turn(conn, session_id: str, agent_id, raw_id: int, system_chunks: list,
                        tools: list, messages: list, response_content: list, log_fn) -> dict:
    """Runs the system-chunk/tool/message dedup steps for one turn.

    IMPORTANT psycopg3 nesting detail this depends on: `conn.transaction()`
    only compiles to a real `SAVEPOINT` when it is entered while ANOTHER
    `conn.transaction()` block from the same connection is still open --
    i.e. genuine Python nesting, not just sequential sibling calls.
    Sibling (non-nested) `with conn.transaction():` blocks are each an
    independent `BEGIN...COMMIT`. That's why everything below lives
    inside ONE outer `with conn.transaction():` for the whole function:
    it's what makes each step's inner `with conn.transaction():` a real
    SAVEPOINT (so a failure in one step rolls back only that step,
    without aborting the others -- the "logs and continues" fault model
    the design spec depends on), AND it's what makes the advisory lock
    actually span every step it's meant to protect, instead of being
    acquired and released before anything it should guard even runs."""
    result = {"history_upto_pos": None, "response_msg_pos": None, "divergence_detected": False}

    try:
        with conn.transaction():  # the ONE real transaction for this whole turn's dedup work
            with conn.cursor() as cur:
                acquire_session_lock(cur, session_id)  # held until this outer block exits

                try:
                    with conn.transaction():  # genuinely nested -> SAVEPOINT
                        upsert_system_chunks(cur, session_id, raw_id, system_chunks)
                except Exception as exc:
                    log_fn("WARNING", f"system chunk dedup failed for raw_id={raw_id}: {exc}")

                try:
                    with conn.transaction():
                        upsert_tool_versions(cur, session_id, raw_id, tools)
                except Exception as exc:
                    log_fn("WARNING", f"tool version dedup failed for raw_id={raw_id}: {exc}")

                # Tracked explicitly rather than inferred from
                # result["history_upto_pos"] being non-None: a legitimate
                # first-turn-with-empty-history call also returns
                # history_upto_pos=None with divergence=False (not an
                # error), so "is None" alone can't distinguish that from
                # a genuine append_messages exception -- only this flag can.
                message_step_succeeded = False
                try:
                    with conn.transaction():
                        history_upto_pos, divergence = append_messages(cur, session_id, agent_id, raw_id, messages)
                        result["history_upto_pos"] = history_upto_pos
                        result["divergence_detected"] = divergence
                        message_step_succeeded = True
                except Exception as exc:
                    log_fn("ERROR", f"message append failed for raw_id={raw_id}: {exc}")

                if message_step_succeeded and not result["divergence_detected"]:
                    try:
                        with conn.transaction():
                            result["response_msg_pos"] = append_response_message(
                                cur, session_id, agent_id, raw_id,
                                result["history_upto_pos"], response_content)
                    except Exception as exc:
                        log_fn("ERROR", f"response append failed for raw_id={raw_id}: {exc}")
    except Exception as exc:
        # Catches a failure in acquiring the lock itself, or -- rarer but
        # real -- the OUTER transaction's own commit failing (e.g. a
        # dropped connection at exactly the wrong moment) after `result`
        # was already populated with positions computed during the (now
        # rolled-back) transaction. Those positions describe work that no
        # longer exists in the database, so they must not be trusted:
        # resetting the whole dict here, WITH divergence_detected forced
        # to True (not False), routes store.py into the same
        # already-tested inline-fallback path real divergence uses --
        # reusing that path rather than inventing a second one, and
        # critically avoiding silently losing this turn's content the
        # same way the missing-fallback bug from the prior review pass
        # did.
        log_fn("ERROR", f"dedup orchestration failed for session {session_id} raw_id={raw_id}: {exc}")
        result = {"history_upto_pos": None, "response_msg_pos": None, "divergence_detected": True}

    return result


def acquire_session_lock(cur, session_id: str) -> None:
    """Postgres advisory lock scoped to the current transaction (released
    automatically at commit/rollback), keyed by a hash of session_id.
    Serializes the message-position read-modify-write across concurrent
    turns for the same session -- concurrent same-session traffic is a
    real, previously-observed failure mode in this codebase (see
    store.py's connection-wedge history), not a hypothetical."""
    cur.execute("select pg_advisory_xact_lock(hashtext(%s))", (session_id,))
