# Remaining dashboard views — spec

**Task source:** grill-to-tasks (_planning/tracker-increment-2/, task 05)
**Path:** small (fast path)
**Depends on:** 03, 04
**Status:** Draft

## 0. Measured facts

### Upstream facts — what tasks 03 and 04 landed (re-verify against the repo before implementing)

- **F1** — From task 04, `tracker/dashboard/`:
  `render_dashboard(conn, *, out_path: Path, now: str) -> int`;
  `payload.build_payload(conn, *, since_epoch_ms=None) -> dict` with keys
  `generated_at, coverage, totals, daily, models, sessions, tools, unknown_models`;
  `svg.line_chart(series: list[Series], *, width, height, title, y_format="usd") -> str` and
  `svg.bar_chart(bars: list[Bar], *, width, height, title, y_format="usd") -> str`;
  frozen dataclasses `Series(label, points: list[tuple[int, float]])` and
  `Bar(label, value, note=None)`. The page shell is `tracker/dashboard/template.html`,
  registered in `pyproject.toml` package-data, with placeholder markers the renderer
  substitutes.
- **F2** — From task 04, `tracker render` exists in `cli.py` with `--since`, `--out`,
  `--open`; `_cmd_collect` calls `render_dashboard` unless `--no-render`. Output is written
  atomically (temp file + `os.replace`) into `settings.dashboard_path`
  (`data_dir / "dashboard.html"`).
- **F3** — From task 03, `tracker/report.py` gained
  `q_by_harness(conn, *, repo=None, since_epoch_ms=None) -> list[Row]` returning keys
  `repo, commit_sha, short_sha, subject, from_ts, to_ts, dirty, messages, cost_usd,
  input_tokens, output_tokens, models, has_unknown`, plus
  `q_unattributed(conn, *, since_epoch_ms=None) -> Row`, and a doctor check
  `"harness windows do not overlap"`.
- **F4** — From task 02, table `harness_windows` (STRICT), primary key `(repo, commit_sha)`,
  columns `repo, commit_sha, from_ts, from_epoch_ms, to_ts, to_epoch_ms, subject, dirty,
  dirty_first_seen, observed_at`. `to_epoch_ms IS NULL` means the window is open. Against the
  real repos there are 113 windows (pi-config 36, ai-skills 71, claude-config 6).
- **F5** — **Cross-task convention, restated inline because it is shared with task 03**: the
  time-range join uses an **exclusive** upper bound —
  `m.ts_epoch_ms >= w.from_epoch_ms AND (w.to_epoch_ms IS NULL OR m.ts_epoch_ms < w.to_epoch_ms)`.
  Windows are contiguous, so an inclusive bound double-counts boundary messages. Messages
  matching no window carry the label `no-window`. Use the same bound and the same label, or
  the dashboard and `tracker report --by-harness` will disagree.

### Repo facts

- **F6** — `experiments` table exists and `tracker/experiments.py` exposes
  `start(conn, name, note=None)`, `stop(conn, name)`, `list_all(conn)` returning rows with
  `name, started_at, ended_at, note, messages, cost_usd`, and
  `report(conn, name)` returning per-model rows with
  `model, agent, messages, input_tokens, output_tokens, avg_latency_ms, cost_usd`.
  `ExperimentError` is raised for unknown or already-open names.
- **F7** — `report.q_tools(conn, *, since_epoch_ms=None)` already supplies tool reliability
  data, and `messages` carries `cache_read_tokens`, `input_tokens`, `cache_write_5m_tokens`,
  `cache_write_1h_tokens`, `retry_count` (`len(usage.iterations) - 1`), `stop_reason`,
  `latency_ms`. `architecture.md` §5 defines cache-hit rate as
  `cacheRead ÷ (cacheRead + input + cacheWrite)`.
- **F8** — 12.3% of stored messages (3,286 of 26,663) fall outside every harness window, and
  `SUM(cost_usd)` skips NULLs so any aggregate can be silently incomplete.
- **F9** — There may be **zero experiments recorded**. `cli.py::_cmd_experiment_list` already
  handles this case with a message pointing at `tracker experiment start`.

## 1. Goal

The dashboard carries all five views from `architecture.md` §4.4, with the comparison view
driven by Experiment windows and harness changes drawn as annotations.

## 2. Interfaces

**`tracker/dashboard/payload.py`** — `build_payload` gains three keys, built from the existing
query functions (F3, F6, F7):

```python
# added to the returned dict:
#   "experiments":   list[Row]  -- from experiments.list_all + per-experiment model breakdown
#   "harness_marks": list[Row]  -- {repo, short_sha, subject, at_epoch_ms, dirty}, one per
#                                  window start inside the coverage range, for annotation
#   "reliability":   {"cache": [...], "tools": [...], "retries": [...]}
```

**`tracker/dashboard/svg.py`** — one new primitive, alongside the existing two:

```python
@dataclass(frozen=True, slots=True)
class Marker:
    at_epoch_ms: int
    label: str
    muted: bool = False     # dirty windows render muted

def line_chart(series, *, width, height, title, y_format="usd",
               markers: list[Marker] | None = None) -> str:
    """Extended: markers draw as vertical rules with rotated labels on the time axis."""
```

Extending `line_chart` with a keyword-only `markers` argument is additive — existing calls
from task 04 must keep working unchanged.

**`tracker/dashboard/template.html`** — three new view sections, following the placeholder
marker contract task 04 established.

**No CLI changes.** `tracker render` and `tracker collect` pick the new views up automatically.

## 3. Behaviors

- **B1** — **Comparison view is Experiment-driven.** It renders one panel per Experiment window
  (`started_at` → `ended_at`, open windows run to now) showing per-model messages, tokens, mean
  latency and cost. It does **not** group by harness window: 113 windows over 7 weeks are far
  too small and uneven to carry a cost signal (ADR-0001). This is the view `architecture.md`
  §4.4 called "same-model comparison across harness fingerprints and experiment windows", and
  it is deliberately narrowed.
- **B2** — **Harness changes are annotations.** Each window start inside the chart's time range
  draws as a vertical rule with a short label (`repo@short_sha`) on the cost-over-time chart
  from task 04. They explain a step change; they never partition the data.
- **B3** — Windows flagged `dirty = 1` render muted, with a legend line stating that the harness
  had uncommitted changes and that **absence of the flag on older windows is not evidence of a
  clean tree** — dirtiness is forward-only and was never observable retroactively (ADR-0003).
- **B4** — With more than ~25 marks in range, labels are thinned (rule drawn, label dropped) so
  the axis stays legible. 113 windows over the full coverage range would otherwise be a wall of
  text. The thinning must be deterministic, not sampled.
- **B5** — **Zero experiments is a normal state** (F9). The comparison view then renders an
  explanatory panel pointing at `tracker experiment start "<name>"`, mirroring what
  `_cmd_experiment_list` already prints. It must not render an empty chart or crash.
- **B6** — **Cache-hit view**: rate over time and per model, computed exactly as
  `cacheRead ÷ (cacheRead + input + cacheWrite)` per `architecture.md` §5 (F7) — not
  `cacheRead ÷ total_tokens`, which would silently include output tokens.
- **B7** — **Reliability view**: tool-error rate per tool name (from `q_tools`), stop-reason
  distribution, and retry incidence from `retry_count`. `architecture.md` §5 keeps reliability
  here deliberately: error→retry loops are a *cost* phenomenon that explains anomalies the cost
  views alone cannot.
- **B8** — Every constraint from task 04 still holds and must be re-verified, not assumed:
  strictly self-contained output (no `<script src>`, no `<link>`, no remote URL), no message
  content in the payload, atomic write, deterministic output apart from `generated_at`, and no
  new runtime dependencies.
- **B9** — Incompleteness stays visible: any view whose rows include unpriced messages carries
  the explicit warning, and the harness annotations do not imply the 12.3% of unattributed
  messages (F8) belong to any window.
- **B10** — The added rendering keeps `collect` within its budget — the whole render adds no
  more than ~1 s and does not push RSS near the unit's `MemoryMax=512M`. Aggregate in SQL.

## 4. Decisions

- Experiments compare, fingerprints annotate —
  [ADR-0001](../../docs/tracker-increment-2/0001-fingerprints-annotate-experiments-compare.md).
  B1 and B2 are that ADR made visual.
- Dirty is sticky and forward-only —
  [ADR-0003](../../docs/tracker-increment-2/0003-first-parent-committer-date-and-sticky-dirty.md);
  B3's legend exists so a reader does not misread an unflagged window as verified clean.
- Extending `line_chart` with a keyword-only `markers` argument rather than adding a second
  chart function keeps one implementation of axes, scaling and formatting.

## 5. Verify commands

```bash
cd ~/Projects/local-agent-tracker
.venv/bin/pytest -q
.venv/bin/pytest -q tests/test_dashboard_views.py
.venv/bin/tracker render --since 60d
grep -cE '<script src|<link |https?://' ~/.local/share/local-agent-tracker/dashboard.html   # must be 0
.venv/bin/tracker doctor
```

## 6. Acceptance criteria

- [ ] **A1** — The rendered page contains all five views: cost by model over time (now with
      harness annotations), cost per session/day, experiment comparison, cache-hit, and
      reliability.
- [ ] **A2** — A test asserts harness marks appear as annotations and that no view groups cost
      by harness window.
- [ ] **A3** — A test asserts the boundary convention (F5): a message exactly on a window
      boundary is attributed once, to the newer window, matching `tracker report --by-harness`.
- [ ] **A4** — A test asserts marker thinning: >25 marks in range yields all rules but a
      reduced, deterministic label set.
- [ ] **A5** — A test asserts the zero-experiments path renders the explanatory panel.
- [ ] **A6** — A test pins the cache-hit formula against hand-computed values, including a row
      with non-zero `cache_write_1h_tokens`.
- [ ] **A7** — A test asserts a dirty window renders muted and the legend text is present.
- [ ] **A8** — Task 04's invariants still hold: no external references, no message content, no
      partial file, deterministic apart from `generated_at`, page under 200 KB against the
      live store.
- [ ] **A9** — `pytest -q` passes in full and `tracker doctor` exits 0.

## 7. Out of scope / constraints

- **Do not change the `harness_windows` schema or `tracker/harness/windows.py`** — flag a
  problem instead; that shape belongs to task 02.
- **Do not change `q_by_harness` or the doctor check** from task 03; consume them as they are.
- **No charting library, no vendored JS blob, no new runtime dependencies.**
- Do not add a stored composite fingerprint id or a before/after harness diff view — ADR-0001
  is explicit that windows are too fine to compare.
- Do not embed raw message rows; the payload stays pre-aggregated.
- No Postgres shipper work (`architecture.md` §4.3 stays a documented seam), and no Grafana
  dashboards — those are user-managed and out of this app's scope.
