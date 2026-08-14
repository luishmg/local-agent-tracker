# Surface harness attribution — spec

**Task source:** grill-to-tasks (_planning/tracker-increment-2/, task 03)
**Path:** small (fast path)
**Depends on:** 02
**Status:** Draft

## 0. Measured facts

### Upstream facts — what task 02 landed (re-verify against the repo before implementing)

- **F1** — Table `harness_windows` (STRICT), primary key `(repo, commit_sha)`, columns:
  `repo TEXT`, `commit_sha TEXT`, `from_ts TEXT`, `from_epoch_ms INTEGER`, `to_ts TEXT NULL`,
  `to_epoch_ms INTEGER NULL`, `subject TEXT`, `dirty INTEGER 0|1`, `dirty_first_seen TEXT`,
  `observed_at TEXT`. Index `idx_harness_windows_range ON harness_windows(repo,
  from_epoch_ms, to_epoch_ms)`. `to_epoch_ms IS NULL` means the window is still open.
- **F2** — `tracker/harness/windows.py` exposes `sync_windows(conn, *, settings, now) -> int`
  and a frozen `Window` dataclass. `sync_windows` is called from `cli.py::_cmd_collect` inside
  its `with transaction(conn):` block. `SCHEMA_VERSION` is `2`.
- **F3** — `Settings.harness_repos: list[Path]` defaults to `~/Projects/{pi-config, ai-skills,
  claude-config}`, overridable via `TRACKER_HARNESS_REPOS`.
- **F4** — Against the real repos there are 113 windows: pi-config 36, ai-skills 71,
  claude-config 6.

### Repo facts

- **F5** — `tracker/report.py` is split deliberately: `q_*` functions return `list[Row]`
  (`Row = dict[str, Any]`) and know nothing about presentation; `render_*` functions turn
  those into `rich` tables. Existing signatures:
  `q_daily(conn, *, since_epoch_ms=None)`, `q_models(conn, *, since_epoch_ms=None)`,
  `q_sessions(conn, *, since_epoch_ms=None, limit=...)`, `q_tools(conn, *, since_epoch_ms=None)`,
  `q_status(conn)`, `q_unknown_models(conn)`, `run_doctor(conn)`, plus formatters
  `_usd`, `_num`, `_pct`, `_ms` and `_since_clause(since_epoch_ms, column="ts_epoch_ms")`.
- **F6** — Doctor checks are declared as data:
  `DOCTOR_CHECKS: tuple[tuple[str, str, str], ...]` of `(name, sql, why)`, and
  `run_doctor(conn)` returns one row per check with keys `check`, `passed`, `violations`,
  `why`. A check **passes when its SQL returns no rows**. `cli.py::_cmd_doctor` exits 1 if any
  check fails.
- **F7** — `cli.py::_cmd_report` builds a `wanted` dict from `--daily/--models/--sessions/--tools`,
  defaults to daily+models when none are given, calls the matching `q_*`, and dispatches through
  a `renderers` dict. It supports `--since` (parsed by `_parse_since` into epoch ms), `--limit`
  and `--json`.
- **F8** — `messages` columns needed here: `ts_epoch_ms INTEGER NOT NULL`, `model TEXT`,
  `agent TEXT`, `cost_usd REAL` (NULL when unpriced), `input_tokens`, `output_tokens`,
  `cache_read_tokens`, `latency_ms`. Index `idx_messages_ts ON messages(ts_epoch_ms)`.
- **F9** — **3,286 of 26,663 messages (12.3%) predate the config repos' first commits** and
  therefore fall outside every window. The corpus starts `2026-06-21T16:04:55.489Z`;
  claude-config's first commit is `2026-06-27T23:04:06-03:00`.
- **F10** — `architecture.md` §6 currently states that the Harness Fingerprint is the automatic
  answer to "same model, before vs after" and that comparisons reduce to
  `GROUP BY model, fingerprint`. `architecture.md` §4.2 lists a `fingerprints` table in its
  schema sketch. Both are now wrong.

## 1. Goal

`tracker report --by-harness` shows spend per config-repo commit window, unattributable rows
are visibly separate rather than silently dropped, and `architecture.md` no longer claims
fingerprints are the comparison unit.

## 2. Interfaces

**`tracker/report.py`** — new query + renderer, matching F5's split exactly:

```python
def q_by_harness(
    conn: sqlite3.Connection,
    *,
    repo: str | None = None,
    since_epoch_ms: int | None = None,
) -> list[Row]:
    """Spend per harness window. One row per (repo, commit_sha), newest first.

    Keys: repo, commit_sha, short_sha, subject, from_ts, to_ts, dirty,
          messages, cost_usd, input_tokens, output_tokens, models, has_unknown
    """

def q_unattributed(conn: sqlite3.Connection, *, since_epoch_ms: int | None = None) -> Row:
    """Messages covered by no window, per repo. Keys: repo, messages, cost_usd, earliest, latest."""

def render_by_harness(rows: list[Row]) -> Any: ...
```

**`tracker/cli.py`** — `report_p` gains `--by-harness` (`action="store_true"`) and
`--repo` (`default=None`, filters to one repo name). Wire into F7's `wanted` dict, `payload`,
and `renderers` dict; `--json` and `--since` must work unchanged.

**`tracker/report.py::DOCTOR_CHECKS`** — one appended check, per F6's `(name, sql, why)` shape:

```
"harness windows do not overlap"
SQL returning any pair of rows for the same repo whose ranges intersect
"ADR-0003: overlapping windows would double-count a message's harness"
```

**Docs changed:** `architecture.md` §6 (rewritten), §4.2 (drop `fingerprints` from the table
list, add `harness_windows`), `README.md` (add the new flags to its command table).

## 3. Behaviors

- **B1** — The join is a **time-range join**, never a column lookup:
  `JOIN harness_windows w ON m.ts_epoch_ms >= w.from_epoch_ms AND (w.to_epoch_ms IS NULL OR
  m.ts_epoch_ms < w.to_epoch_ms)`. The upper bound is **exclusive** — windows are contiguous
  (commit *n*'s `to` equals commit *n-1*'s `from`), so an inclusive bound double-counts every
  message landing exactly on a boundary.
- **B2** — A message joins to **at most one window per repo** and to one window in each repo
  independently. `q_by_harness` therefore reports per repo; it never multiplies rows across
  repos and never invents a composite identity (ADR-0001).
- **B3** — Messages outside every window for a repo are **not** silently dropped.
  `q_by_harness` returns them under a synthetic `commit_sha = None` / `repo = <repo>` row
  labelled `no-window`, and `render_by_harness` prints it distinctly. Given F9 this is 12.3%
  of the corpus — invisible omission would make every total quietly wrong.
- **B4** — `SUM(cost_usd)` skips NULLs, so every aggregate carries `has_unknown` and the
  renderer surfaces it, exactly as `report.py`'s module docstring already requires for the
  existing reports. A window containing unpriced messages renders as incomplete, not cheap.
- **B5** — A window with `dirty = 1` is marked in the rendered output (e.g. a `*` on the sha
  with a legend line) because its spend may have run against uncommitted config. Rows in a
  dirty window are still reported — flagged, not hidden.
- **B6** — `--repo <name>` filters to one repo by its `harness_windows.repo` value (the
  directory basename, e.g. `ai-skills`). An unknown name prints the available names and exits
  non-zero rather than rendering an empty table.
- **B7** — With `--json`, `q_by_harness` and `q_unattributed` output appear under
  `by_harness` and `unattributed` keys, using the same `json.dumps(payload, indent=2,
  default=str)` path as the existing reports.
- **B8** — The new doctor check passes on an empty `harness_windows` table (vacuously true) —
  a fresh store with collection never run must not fail `tracker doctor`.
- **B9** — `architecture.md` §6 is rewritten to state that fingerprints annotate and
  Experiments compare, citing ADR-0001, and §4.2's schema sketch replaces `fingerprints` with
  `harness_windows`. The rewrite must not delete §6's description of the Experiment mechanism,
  which is unchanged and is now the primary one.

## 4. Decisions

- Fingerprints annotate; Experiments compare —
  [ADR-0001](../../docs/tracker-increment-2/0001-fingerprints-annotate-experiments-compare.md).
  This is why the report is a per-repo *breakdown* and not a before/after diff view.
- Unattributable rows get an explicit state, never a guessed commit —
  [ADR-0002](../../docs/tracker-increment-2/0002-harness-windows-table-not-message-columns.md),
  same rule ADR-0004 applies to unknown pricing.
- Dirty semantics —
  [ADR-0003](../../docs/tracker-increment-2/0003-first-parent-committer-date-and-sticky-dirty.md).
  Note that absence of the dirty flag on historical rows is **not** evidence of a clean tree;
  the flag is forward-only.
- This task carries the `architecture.md` correction rather than a separate docs task, so the
  doc and the code that contradicts it change together and cannot drift.
- **Cross-task convention** (also applies to task 05): the exclusive upper bound in B1 and the
  `no-window` label in B3 are shared by every query that touches `harness_windows`. Any query
  written elsewhere must use the same bound, or the two surfaces will disagree about boundary
  messages.

## 5. Verify commands

```bash
cd ~/Projects/local-agent-tracker
.venv/bin/pytest -q
.venv/bin/pytest -q tests/test_report_by_harness.py
.venv/bin/tracker report --by-harness --since 30d
.venv/bin/tracker report --by-harness --repo ai-skills --json
.venv/bin/tracker doctor          # must exit 0, including the new check
```

## 6. Acceptance criteria

- [ ] **A1** — `tracker report --by-harness` renders one section per repo, newest window first,
      with message counts and cost.
- [ ] **A2** — A test proves boundary handling: a message whose `ts_epoch_ms` equals a window's
      `to_epoch_ms` is counted **once**, in the newer window.
- [ ] **A3** — A test proves the no-window state: messages before a repo's first commit appear
      in the `no-window` row and are excluded from every commit window's totals.
- [ ] **A4** — A test proves `has_unknown` propagates: a window containing an unpriced message
      renders its incompleteness rather than a smaller number.
- [ ] **A5** — A test proves `--repo` filters, and an unknown repo name exits non-zero.
- [ ] **A6** — `tracker report --by-harness --json` emits `by_harness` and `unattributed` keys.
- [ ] **A7** — The new doctor check exists, passes on an empty table, and fails on a
      hand-inserted overlapping pair.
- [ ] **A8** — `architecture.md` §6 no longer claims `GROUP BY model, fingerprint` is the
      comparison, cites ADR-0001, and §4.2 lists `harness_windows` instead of `fingerprints`.
- [ ] **A9** — `README.md`'s command table documents `--by-harness` and `--repo`.
- [ ] **A10** — `pytest -q` passes in full.

## 7. Out of scope / constraints

- **Do not change `tracker/harness/windows.py` or the `harness_windows` schema.** If the table
  turns out to be wrong, flag it — a schema change belongs to task 02, and other work depends
  on that shape.
- **Do not touch the `messages` table** (no columns, no backfill).
- **No dashboard work.** Rendering HTML is tasks 04 and 05.
- Do not add a composite fingerprint id, a `fingerprints` table, or a before/after diff view —
  ADR-0001 is explicit that windows are too fine to compare.
- Do not rewrite the existing `q_*`/`render_*` functions; add alongside them.
- No new runtime dependencies.
