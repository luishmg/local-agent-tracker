# Dashboard renderer + SVG primitives — spec

**Task source:** grill-to-tasks (_planning/tracker-increment-2/, task 04)
**Path:** substantial (full chain)
**Depends on:** —
**Status:** Draft

## 0. Measured facts

- **F1** — `tracker/config.py` already exposes the output path:
  `Settings.dashboard_path -> self.data_dir / "dashboard.html"` (docstring: *"Where `tracker
  render` will write. Unused in increment 1."*). `data_dir` defaults to
  `$XDG_DATA_HOME/local-agent-tracker`, falling back to `~/.local/share/local-agent-tracker`.
  Settings are reached via `get_settings()` (`@lru_cache`, no module-level singleton) with
  `reset_settings()` for tests.
- **F2** — Payload sizes measured against the live store (26,663 messages):
  **day × model × agent = 146 groups = 21,363 bytes of JSON**; hour × model = 623 groups;
  `sessions` table = 401 rows. Raw message rows would be 26,663 and grow without bound
  (`architecture.md` §4.2 keeps everything forever).
- **F3** — `tracker/report.py` is split deliberately: `q_*` functions return `list[Row]`
  (`Row = dict[str, Any]`) and know nothing about presentation; `render_*` produce `rich`
  tables. Its module docstring states the deferred dashboard *"embeds the same dicts as JSON,
  so it will reuse the query half untouched rather than growing a second set of SQL."*
  Available: `q_daily(conn, *, since_epoch_ms=None)`,
  `q_models(conn, *, since_epoch_ms=None)`,
  `q_sessions(conn, *, since_epoch_ms=None, limit=...)`,
  `q_tools(conn, *, since_epoch_ms=None)`, `q_status(conn)`, `q_unknown_models(conn)`.
- **F4** — `cli.py` builds its parser in `build_parser()`; each subparser sets
  `set_defaults(func=_cmd_*)` and every `_cmd_*` returns an int exit code (0 ok, 1 handled
  failure, 2 misuse). `_cmd_collect` opens the store with
  `open_db(settings.database_path, cache_kib=settings.sqlite_cache_kib)`, runs
  `collect(...)`, then derivations inside `with transaction(conn):`, then prints a one-line
  run summary unless `--quiet`.
- **F5** — `_cmd_report` uses `_parse_since(value)` to turn `30d` / `12h` / `2026-07-01` into
  epoch milliseconds; read-only commands open with `open_db(..., create=False)`.
- **F6** — The systemd unit runs the collector with `ProtectHome=read-only` and
  `ReadWritePaths=%h/.local/share/local-agent-tracker` — the data dir is the **only** writable
  location. `MemoryMax=512M`; measured peak RSS on a full backfill is 125 MB.
- **F7** — Runtime dependencies are exactly `pydantic`, `pydantic-settings`, `rich`, `httpx`.
  Dev adds `pytest`, `pytest-mock`, `pytest-cov`. Package data is declared in `pyproject.toml`
  under `[tool.setuptools.package-data]` as `tracker = ["pricing/data/*.json",
  "pricing/data/ACTIVE"]`.
- **F8** — `tests/conftest.py` provides an autouse `isolated_env(tmp_path, monkeypatch)`
  fixture plus a `settings` fixture; `tests/factories.py` builds synthetic rows.
  `tests/test_fixtures_are_synthetic.py` and `tests/test_no_raw_field_names_leak.py` sweep for
  real content leaking into the repo — the dashboard's output must never contain message text.
- **F9** — Store coverage as of 2026-07-29: 22,929 claude-code + 3,734 pi messages, 401
  sessions, `2026-06-21T16:04:55.489Z` → `2026-07-29T16:22:21.563Z`. 12.3% of messages predate
  the config repos' first commits.

## 1. Goal

`tracker render` writes a self-contained `dashboard.html` carrying the cost-over-time and
cost-per-session/day views, and every `tracker collect` run refreshes it.

## 2. Interfaces

**New package** `tracker/dashboard/`:

```python
# tracker/dashboard/__init__.py
def render_dashboard(conn: sqlite3.Connection, *, out_path: Path, now: str) -> int:
    """Write the self-contained dashboard. Returns bytes written."""

# tracker/dashboard/payload.py
def build_payload(conn: sqlite3.Connection, *, since_epoch_ms: int | None = None) -> dict:
    """Pre-aggregated data for the page. Reuses report.q_* — adds no SQL of its own.

    Keys: generated_at, coverage {earliest, latest}, totals, daily, models,
          sessions, tools, unknown_models
    """

# tracker/dashboard/svg.py
def line_chart(series: list[Series], *, width: int, height: int, title: str,
               y_format: str = "usd") -> str:
    """Multi-series time-series chart as an <svg> string."""

def bar_chart(bars: list[Bar], *, width: int, height: int, title: str,
              y_format: str = "usd") -> str:
    """Horizontal or vertical bar chart as an <svg> string."""

@dataclass(frozen=True, slots=True)
class Series:
    label: str
    points: list[tuple[int, float]]   # (epoch_ms, value)

@dataclass(frozen=True, slots=True)
class Bar:
    label: str
    value: float
    note: str | None = None
```

**New template asset** `tracker/dashboard/template.html` — the page shell with inline CSS and
inline JS, containing placeholder markers the renderer substitutes. Register it in
`pyproject.toml`'s `[tool.setuptools.package-data]` alongside the existing pricing entries
(F7), or it will not survive `pip install -e .`.

**`tracker/cli.py`** — new `render` subparser: `--since` (same `_parse_since` semantics as
`report`), `--out` (default `settings.dashboard_path`), `--open` (print the `file://` URL, do
not launch a browser). `_cmd_render` opens with `create=False` and returns 0/1.
`_cmd_collect` calls `render_dashboard(...)` after its derivations and adds the output path to
its run summary line; a new `--no-render` flag skips it.

**Downstream promises** — consumed by task 05; do not rename or reshape without flagging:
`build_payload`, `render_dashboard`, `line_chart`, `bar_chart`, `Series`, `Bar`, and the
placeholder-marker contract in `template.html`.

## 3. Behaviors

- **B1** — The output is **strictly self-contained**: inline `<style>`, inline `<script>`,
  data embedded as a JSON literal. **No** `<link>`, no `<script src>`, no `@import`, no
  webfont, no remote image, no `fetch`/`XHR`. Opening it with the network off must produce an
  identical page (`architecture.md` §4.4).
- **B2** — The embedded payload is **pre-aggregated only** (F2): daily × model × agent
  aggregates, session rollups, tool/reliability counts, coverage and totals. Raw message rows
  are never embedded. Expected size ~21 KB of data (F2), well under 200 KB total.
- **B3** — `build_payload` calls `report.q_*` (F3) and adds no new SQL. If a needed shape does
  not exist as a `q_*`, add it to `report.py` next to its peers rather than writing SQL in the
  dashboard package.
- **B4** — Charts are hand-rolled SVG emitted by Python. No charting library, no vendored JS
  blob (F7). The inline `<script>` is limited to interactions the page genuinely needs — table
  sorting, series toggling, a `<details>` disclosure — and the page must render meaningfully
  with JavaScript disabled.
- **B5** — Two views ship here: **cost by model over time** (multi-series line, one series per
  model, daily buckets) and **cost per session/day** (bar chart plus a sortable session table).
  Each view states its own coverage window and message count.
- **B6** — Incompleteness is visible. `SUM(cost_usd)` skips NULLs, so any view whose underlying
  rows include unpriced messages shows an explicit warning with the count and the model names —
  the same rule `report.py`'s docstring already imposes on the terminal reports. A total that
  is incomplete must never look merely small.
- **B7** — The write is **atomic**: render to a temp file in the same directory, `fsync`,
  then `os.replace` onto `dashboard_path`. The file is re-rendered every 5 minutes while a
  browser may have it open; a half-written file must never be observable.
- **B8** — Only `settings.data_dir` is written to (F6). No temp files outside it — `PrivateTmp=true`
  and `ProtectSystem=strict` are in force. `--out` pointing elsewhere is allowed for manual
  runs but is not what `collect` uses.
- **B9** — Rendering is bounded: it must add no more than ~1 s to a `collect` run and must not
  push RSS near `MemoryMax=512M` (F6). Aggregate in SQL, not in Python over 26k rows.
- **B10** — **No message content, ever.** The payload carries counts, costs, model ids, session
  ids, timestamps and tool names only — never prompt text, file paths from transcripts, or
  session summaries (`architecture.md` §8). Titles and labels are generated, not copied from
  transcript data.
- **B11** — An empty store renders a valid page saying so, rather than crashing or emitting a
  chart with no axes.
- **B12** — Output is **deterministic** apart from `generated_at`: rendering the same store
  twice produces byte-identical HTML except that field. This is what makes the output diffable
  and testable.

## 4. Decisions

- Hand-rolled SVG over a vendored chart library: the repo is deliberately near-dependency-free
  (F7), the views are time series and bars, and the local file's job is *glanceable* — the
  interactive exploration case belongs to Grafana, whose feeder (the Postgres shipper, §4.3) is
  deferred out of this increment. No ADR: the choice is cheap to reverse.
- Pre-aggregated payload over raw rows: 21 KB versus a file that grows forever with a store
  that never prunes (F2, `architecture.md` §4.2).
- Rendering inside `collect` as well as standalone: `architecture.md` §4.4 specifies both, and
  a dashboard that only refreshes when asked is stale exactly when it is opened.
- Atomic replace rather than in-place write: the 5-minute timer guarantees a re-render will
  eventually land while the file is being read.

## 5. Verify commands

```bash
cd ~/Projects/local-agent-tracker
.venv/bin/pytest -q
.venv/bin/pytest -q tests/test_dashboard.py
.venv/bin/tracker render --since 30d
.venv/bin/tracker collect --quiet          # refreshes the dashboard as a side effect
ls -la ~/.local/share/local-agent-tracker/dashboard.html
grep -cE '<script src|<link |https?://' ~/.local/share/local-agent-tracker/dashboard.html   # must be 0
```

## 6. Acceptance criteria

- [ ] **A1** — `tracker render` writes `dashboard.html` to `settings.dashboard_path` and
      exits 0.
- [ ] **A2** — A test asserts the output contains no `<script src=`, no `<link `, and no
      `http://` or `https://` URL.
- [ ] **A3** — A test asserts no raw message content reaches the payload, in the spirit of
      `tests/test_no_raw_field_names_leak.py` — a canary string stored in a transcript fixture
      must not appear in the rendered HTML.
- [ ] **A4** — A test renders twice and asserts byte-identical output apart from
      `generated_at`.
- [ ] **A5** — A test renders against an empty store and asserts a valid page with an explicit
      "no data" message.
- [ ] **A6** — A test asserts the unpriced warning appears when a payload contains a message
      with `cost_usd IS NULL`.
- [ ] **A7** — A test asserts atomicity: no partial file is left behind when rendering raises
      mid-way (e.g. the target still holds the previous content).
- [ ] **A8** — Against the live store, the rendered file is under 200 KB and both views show
      data across the full coverage window.
- [ ] **A9** — `tracker collect` refreshes the dashboard, and `--no-render` skips it.
- [ ] **A10** — `pytest -q` passes in full.

## 7. Out of scope / constraints

- **No harness views.** Anything reading `harness_windows` is task 05. This task must not
  import from `tracker/harness/` or query that table.
- **No cache-hit, retry, or tool-error views** — also task 05.
- **No charting library and no vendored JS blob.** No new entries in `[project.dependencies]`.
- **No server, no CLI browser launch.** `--open` prints a `file://` URL; it does not call
  `webbrowser.open`.
- Do not modify the existing `render_*` (rich table) functions in `report.py`; the dashboard
  reuses the `q_*` half only.
- Do not write outside `settings.data_dir` during a `collect` run.
- Do not change the `messages` schema or `SCHEMA_VERSION`.
