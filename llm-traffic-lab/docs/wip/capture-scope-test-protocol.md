# Capture scope — test protocol

**Setup is done.** Postgres + mitm proxy are up, `psql` is installed
locally, and `HTTPS_PROXY`/`HTTP_PROXY`/`NODE_EXTRA_CA_CERTS` are set as
**persistent User env vars** (registry-backed — survives reboots, picked
up by any *new* process; anything already running won't see it).

**Known side effect while this is active**: other proxy-aware CLI tools
(`git`, `curl`, `pip`, ...) will likely throw certificate errors — they
don't trust the mitm CA the way `NODE_EXTRA_CA_CERTS` makes Claude Code
trust it. They won't silently misbehave or write anything to this DB
(`addon.py` only captures hosts matching `api.anthropic.com`), just expect
errors if you do unrelated CLI work during this test window.

## How to run each test

For every row: send a prompt that includes the **tag** exactly as
written, e.g. *"Reply with exactly the word done. Tag: MITMTEST-C3"*.
Nothing else about the prompt matters. Do them in order — C5 and the
Desktop-reopen rows depend on earlier steps.

## How to check what got captured

Ask me to run this (or run it yourself with the local `psql`):

```sql
select r.id, r.session_id, r.captured_at,
       substring(r.data::text from position('MITMTEST' in r.data::text) for 40) as tag
from raw_data r
where r.data::text ilike '%MITMTEST%'
order by r.captured_at desc;
```

Every row that shows up here got captured. Anything you sent that's
**missing** from this list did not.

---

## A. CLI (this machine)

| # | Tag | Scenario | Steps | Expected |
|---|---|---|---|---|
| C1 | `MITMTEST-C1` | Terminal + session both predate setup | *Optional — only if you already have a `claude` session open in another window from before today.* Send the tag there. | Not captured |
| C2 | `MITMTEST-C2` | Old terminal, fresh `claude` | *Optional, same pre-existing terminal as C1.* Exit that session, run `claude` fresh in the same window, send the tag. | Not captured |
| C3 | `MITMTEST-C3` | New terminal, new session | Open a **brand new** terminal window, run `claude`, send the tag. | Captured |
| C4 | `MITMTEST-C4` | New terminal, resumed session | In a brand new terminal (same working directory as C3), run `claude --continue`, send the tag. | Captured |
| C5 | `MITMTEST-C5` | After cleanup | **Do this last.** Ask me to run cleanup, then open a fresh terminal, run `claude`, send the tag. | Not captured |

## B. Claude Desktop — Windows (this machine)

Desktop is already running (MSIX install) from before this setup — good,
that covers the "already-open" rows for free.

| # | Tag | Surface | Steps | Expected |
|---|---|---|---|---|
| D1 | `MITMTEST-D1-CHAT-OLD` | Chat, already-open instance | In the Desktop window already open, continue an existing chat thread, send the tag. | Unknown — this is the question |
| D2 | `MITMTEST-D2-CHAT-NEW` | Chat, reopened | Fully quit Desktop (tray icon → Quit, not just closing the window), relaunch it, start a **new** chat, send the tag. | Unknown |
| D3 | `MITMTEST-D3-CHAT-RESUME` | Chat, reopened + resumed | With Desktop reopened from D2, open an **old** existing thread, send the tag. | Unknown |
| D4 | `MITMTEST-D4-COWORK-OLD` | Cowork, already-open instance | In the already-open instance, an existing Cowork session, send the tag. | Unknown |
| D5 | `MITMTEST-D5-COWORK-NEW` | Cowork, reopened | After quit+relaunch, start a **new** Cowork session, send the tag. | Unknown |
| D6 | `MITMTEST-D6-COWORK-RESUME` | Cowork, reopened + resumed | After quit+relaunch, resume an **old** Cowork session, send the tag. | Unknown |
| D7 | `MITMTEST-D7-CODE-OLD` | Code tab, already-open instance | In the already-open instance, an existing Code-tab session, send the tag. | Unknown (likely captured — same subprocess as CLI) |
| D8 | `MITMTEST-D8-CODE-NEW` | Code tab, reopened | After quit+relaunch, a **new** Code-tab session, send the tag. | Unknown (likely captured) |
| D9 | `MITMTEST-D9-CODE-RESUME` | Code tab, reopened + resumed | After quit+relaunch, resume an **old** Code-tab session, send the tag. | Unknown (likely captured) |

## C. Claude Desktop — macOS (send to a colleague later)

Same 9 rows as section B, same tags with a `-MAC` suffix (e.g.
`MITMTEST-D2-CHAT-NEW-MAC`) so results don't collide with the Windows run.
Needs its own connection setup on that machine first — not part of this
round.

---

## After testing

Tell me which tags landed vs. didn't (or just ask me to run the query
above) and we'll fold the real results back into
`docs/wip/mitm-lab-connect-skill.md`.
