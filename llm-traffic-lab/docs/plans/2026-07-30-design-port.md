# Porting the Nocturne design into the Flask UI

Source: `design/` (gitignored) — 4 `.dc.html` prototypes + a 660-line handover
README from Claude design. The README is authoritative for look, copy and
structure; this plan records only where reality diverges from it and what we do
about that.

## What the design gets right about our data

The prototype used our real figures. Its "3,033 turns / max session" is a real
session (`f0e70a23`), the 313,499-char turn is real, RTL content is real (78
Hebrew turns). Median $0.14, max $140.86, the 1,006x ratio, the token mix — all
verbatim from the DB. So the log-scale distribution, the truncation rules and the
RTL handling are solving real problems, not hypothetical ones.

## Where reality diverges — and the decision

### 1. Classification coverage is far worse than the design assumes

The design's "budget by type of work" card shows 6 categories with unclassified
at 36%. Reality, computed from `worker_findings`:

| Bucket | Turns | Cost | % |
|---|---|---|---|
| (no classifier ran) | 3,633 | $132.66 | 40.5% |
| development | 2,292 | $119.86 | 36.6% |
| unclassified | 599 | $39.98 | 12.2% |
| research | 694 | $34.34 | 10.5% |
| operations | 23 | $0.67 | 0.2% |

`debugging` and `planning_design` do not appear at all from the deterministic
fingerprint. **There are two distinct gaps, not one**: turns a classifier
labelled "unclassified", and turns no classifier ever saw. The design has a
single hatched bucket.

**Decision:** render both, both hatched, stacked adjacently and labelled
distinctly ("unclassified" vs "not yet classified"). Collapsing them would
overstate coverage — the opposite of principle 2 (measured vs inferred must never
look alike). This makes the honest total gap 52.7%, not 36%.

### 2. `turn_classification` is not the table to read

`turn_classification` holds **155 rows**; `worker_findings` holds **3,608** for
the same worker. `backfill_findings.py` only ever wrote `worker_findings`, so the
passthrough table covers 2% of turns while the real source covers 53%.

**Decision:** all UI classification queries read `worker_findings`. Do not
"fix" this by backfilling the passthrough table — it is a denormalised
convenience copy, and one source of truth is better than two that disagree.
(`sessions.classification` is likewise always NULL — already documented.)

### 3. "Average price of a task" has almost no data

The design shows 18 tasks across 5 types averaging $8.46. Reality: **2 sessions**
have any LLM ticket correlation, and 46 of 73 have no attribution at all.

**Decision:** build the card exactly as designed, but it will render its empty
state on day one. Do not fake it and do not omit it — it is the card that shows
why FHP-45 (correlator backfill) matters. The footnote already says "46 of 73
sessions have no ticket"; that number does the work.

### 4. Budget is not in the database

$100,000/month is invented for the design.

**Decision:** `BUDGET_USD = 100_000` as a module constant with a comment saying
it is a placeholder, not a measured figure. Everything derived from it (% of
budget, remaining, projected) is arithmetic on a made-up number — so it must not
carry the "measured" green treatment. Design already uses gold for these.

### 5. Multi-month scope has one month of data

Capture began Jul 9. The month select has one real option.

**Decision:** build the select data-driven from `min(started_at)` so it grows,
exactly as the README anticipates.

## Phases

**Status: complete (2026-07-30).** All five phases landed across commits
872451b, 3d6d88c, c7b2db4, 7c7690b, 40fabfb, afcb008. What follows is the plan
as executed.

- **P0 — Foundations.** One `static/app.css` with the token blocks (`:root` dark,
  `:root[data-theme=light]`, `prefers-color-scheme` fallback), `[data-metal]`
  rules, the hatch fill, and classes lifted from the prototypes' inline styles
  (card, metric row, bar, table, tab, chip, seg control). `base.html` with the
  sticky two-row header, nav tabs, theme toggle. Fonts: system fallback stacks
  first; self-hosting Inter / IBM Plex Mono / Noto Sans Hebrew is a follow-up.
- **P1 — Query layer.** Everything the four pages need, in `queries.py`.
- **P2 — Dashboard.** The demo surface, and the biggest page.
- **P3 — Session view.** Per-turn cost, cost-ordered transcript, RTL per turn,
  measured/inferred split rails.
- **P4 — Tagging.** Reading pane + keyboard rail. Model output stays out.
- **P5 — Ask.** Query disclosure, and the refusal path when the data can't
  support an answer.

## Invariants carried from the current app

- Taggers never see model output. The design states this independently; it is now
  doubly required.
- Main thread only in transcripts (`agent_id is null`); sub-agent turns are
  separate conversations and interleave if mixed.
- `strip_injected()` on displayed turn text.
- Port 8091 stays bound to `127.0.0.1`; auth unchanged.
- Every token query joins `raw_data` and filters `/v1/messages` (`REAL_TURNS`).


## Outcome

All four pages plus login are ported and deployed. 20 tests pass; the suite now
copies the code under test into the container, which it previously did not.

Bugs found by the port itself, each of which produced plausible output rather
than an error:

| Bug | Symptom | Why it mattered |
|---|---|---|
| `max(bucket)` on session activity | Every row read "unclassified 1.00" | Alphabetical max, and "unclassified" sorts last |
| `tests/run.sh` copied only tests | Mutation check returned green | Suite ran against the image, not the edit |
| Abbreviated counts (`3.03k`) | Looked like estimates | The design rests on measured figures looking measured |
| Chat invented pricing | $210.96 vs the dashboard's $140.86 | Two pages disagreeing makes both untrustworthy |
| Font filenames keyed on family+subset | Plex Mono 400 silently overwritten by 600 | Same subset ships one file per weight |
| Empty-session dict shape | KeyError on 1-turn sessions | The exact case the layout exists to hold |
| Queue ordered purely by date | Opened on a transcript reading "quota" / "#" | Nothing to judge; burns tagger attention |

## Deferred

* The dashboard `Session` tab lands on the most expensive session; there is no
  session picker. Fine while the sessions table is the way in.
* `tag_list.html` and the older `session_activity` / `activity_breakdown` /
  `sessions_list` query paths are now unused by any template. Left in place
  rather than deleted in the same change that added their replacements.
* Transcript paging ("Load next 20 turns") is not built; the tagging page has
  three fixed transcript modes instead.
