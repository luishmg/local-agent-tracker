# Harness window derivation + storage — spec

**Task source:** grill-to-tasks (_planning/tracker-increment-2/, task 02)
**Path:** substantial (full chain)
**Depends on:** —
**Status:** Draft

## 0. Measured facts

- **F1** — The three Harness repos and their measured shape (2026-08-13):

  | repo | path | first-parent commits | first commit (committer date) | merges | author≠committer | dirty now |
  |---|---|---|---|---|---|---|
  | pi-config | `~/Projects/pi-config` | 36 | `2026-06-21T19:38:42-03:00` | 1 | 0 | **yes** (`M config/gateway.json`) |
  | ai-skills | `~/Projects/ai-skills` | 71 | `2026-06-21T14:29:38-03:00` | 5 | 3 | no |
  | claude-config | `~/Projects/claude-config` | 6 | `2026-06-27T23:04:06-03:00` | 0 | 0 | no |

  All three have a `main` branch. ai-skills also has a live side branch
  `readme-k8s-manifest-harness`.
- **F2** — Walking all three with `git log --first-parent main --format='%H %cI'` costs
  **14 ms** total.
- **F3** — `git --no-optional-locks status --porcelain` reports changes **without** rewriting
  `.git/index` (verified: index mtime unchanged across the call). This is what makes dirty
  detection safe under the service unit's `ProtectHome=read-only`.
- **F4** — The store holds 26,663 messages spanning `2026-06-21T16:04:55.489Z` →
  `2026-07-29T16:22:21.563Z`. **3,286 of them (12.3%) predate claude-config's first commit**;
  the corpus also starts before pi-config's first commit that same evening.
- **F5** — `tracker/db/schema.py` has `SCHEMA_VERSION = 1`; `migrate(conn)` is
  `conn.executescript(DDL)` where every statement is `CREATE TABLE/INDEX IF NOT EXISTS`,
  followed by an upsert of `schema_version` into `meta`. **There is no `ALTER TABLE` path.**
  Every table is declared `STRICT`.
- **F6** — `messages` (STRICT) has `dedup_key TEXT PRIMARY KEY`, `agent`, `ts TEXT NOT NULL`
  (ISO-8601 UTC), `ts_epoch_ms INTEGER NOT NULL`, `model`, `cost_usd REAL`, `cost_source`,
  and index `idx_messages_ts ON messages(ts_epoch_ms)`.
- **F7** — `tracker/config.py` defines `class Settings(BaseSettings)` with
  `model_config = SettingsConfigDict(env_prefix="TRACKER_", env_file=".env",
  env_file_encoding="utf-8", extra="ignore")`. Every path field uses
  `Field(default_factory=...)`, and a `@field_validator(..., mode="after")` named `_expand`
  calls `.expanduser()`. Access is via `get_settings()` (`@lru_cache`), with
  `reset_settings()` for tests — there is deliberately no module-level singleton.
- **F8** — `tracker/ingest/pipeline.py` exposes
  `collect(conn, *, settings: Settings, pricing: PricingTable, max_seconds: int | None = None,
  max_files: int | None = None, progress: Callable[[SourceFile, int], None] | None = None)
  -> RunStats`, a `@dataclass(slots=True) class RunStats`, and `cli.py::_cmd_collect` runs
  derivations after it inside `with transaction(conn):` — `backfill_latency(conn,
  only_null=...)` then `rebuild_sessions(conn, now=..., since_epoch_ms=...)`.
- **F9** — `tests/conftest.py` provides an autouse `isolated_env(tmp_path, monkeypatch)`
  fixture and a `settings` fixture; the suite is hermetic and points every path at `tmp_path`.

## 1. Goal

Every Collector Run derives Harness Windows from the config repos' git history into a new
`harness_windows` table, so any message can be resolved to the commits that were HEAD when it
was produced — or to an explicit absence.

## 2. Interfaces

**New table** in `tracker/db/schema.py`'s `DDL` (append; do not reorder existing statements),
and bump `SCHEMA_VERSION` to `2`:

```sql
CREATE TABLE IF NOT EXISTS harness_windows (
  repo            TEXT NOT NULL,     -- directory basename, e.g. 'ai-skills'
  commit_sha      TEXT NOT NULL,     -- full 40-char sha
  from_ts         TEXT NOT NULL,     -- ISO-8601 UTC, committer date of this commit
  from_epoch_ms   INTEGER NOT NULL,
  to_ts           TEXT,              -- NULL = still open (this is HEAD)
  to_epoch_ms     INTEGER,           -- NULL = still open
  subject         TEXT,              -- commit subject, for display only
  dirty           INTEGER NOT NULL DEFAULT 0 CHECK (dirty IN (0,1)),
  dirty_first_seen TEXT,             -- ISO-8601 UTC of the first dirty observation
  observed_at     TEXT NOT NULL,     -- last time this row was refreshed
  PRIMARY KEY (repo, commit_sha)
) STRICT;

CREATE INDEX IF NOT EXISTS idx_harness_windows_range
       ON harness_windows(repo, from_epoch_ms, to_epoch_ms);
```

**New module** `tracker/harness/__init__.py` and `tracker/harness/windows.py`:

```python
@dataclass(frozen=True, slots=True)
class Window:
    repo: str
    commit_sha: str
    from_ts: str
    from_epoch_ms: int
    to_ts: str | None
    to_epoch_ms: int | None
    subject: str | None
    dirty: bool

def walk_repo(path: Path, *, now: str) -> list[Window]:
    """Derive every Window for one repo from its git history. [] if not a git repo."""

def sync_windows(conn: sqlite3.Connection, *, settings: Settings, now: str) -> int:
    """Rebuild all windows for every configured repo. Returns rows written."""
```

**New `Settings` field** in `tracker/config.py`, following F7's conventions exactly:

```python
harness_repos: list[Path] = Field(
    default_factory=lambda: [
        Path.home() / "Projects" / "pi-config",
        Path.home() / "Projects" / "ai-skills",
        Path.home() / "Projects" / "claude-config",
    ]
)
```

Add `harness_repos` to the `_expand` validator's field list so `~` survives the environment
round-trip. Override via `TRACKER_HARNESS_REPOS` (pydantic-settings parses a JSON array for a
`list[Path]` field).

**Changed:** `cli.py::_cmd_collect` calls `sync_windows(...)` inside the existing
`with transaction(conn):` block, before `backfill_latency`. `cli.py::_cmd_config` gains a
`harness_repos` row.

**Downstream promises** — consumed by task 03 and task 05; do not rename or reshape without
flagging: the `harness_windows` table and its column names, `Window`, and `sync_windows`.

## 3. Behaviors

- **B1** — `walk_repo` runs `git -C <path> --no-optional-locks log --first-parent
  <default-branch> --format=%H%x00%cI%x00%s`, newest-first. The default branch is resolved from
  `git symbolic-ref --short refs/remotes/origin/HEAD`, falling back to the current `HEAD`'s
  branch name. **Committer date, first-parent only** — merges collapse to one landing point and
  rebased commits are dated when they landed here (ADR-0003, and F1 shows 5 merges and 3
  rebased commits in ai-skills).
- **B2** — Windows are contiguous and non-overlapping per repo: commit *n*'s `to_ts` is commit
  *n-1*'s `from_ts` (walking newest-first), and the newest commit's `to_ts` / `to_epoch_ms` are
  `NULL`, meaning open. No window exists before a repo's first commit — that gap is the point
  of F4 and must not be backfilled to epoch 0.
- **B3** — All timestamps are normalized to **UTC** ISO-8601 with a `Z` suffix, matching
  `messages.ts` (F6). `%cI` emits a local offset (`-03:00`); converting is mandatory or every
  range join is silently off by three hours.
- **B4** — Dirty detection runs `git -C <path> --no-optional-locks status --porcelain` (F3).
  Non-empty output marks the **open** window (`to_ts IS NULL`) dirty. Closed windows are never
  newly marked dirty — dirtiness cannot be observed retroactively.
- **B5** — **Dirty is sticky.** `sync_windows` rebuilds wholesale but must UPSERT on
  `(repo, commit_sha)` with `dirty = MAX(excluded.dirty, harness_windows.dirty)` and
  `dirty_first_seen = COALESCE(harness_windows.dirty_first_seen, excluded.dirty_first_seen)`.
  A `DELETE` + `INSERT` erases every dirty observation ever made (ADR-0003) — that is the
  specific bug this behavior exists to prevent.
- **B6** — Rows for commits no longer reachable (history rewritten, repo removed from config)
  are deleted for the repos being synced, in the same transaction as the rebuild. Repos not
  currently configured are left untouched rather than purged.
- **B7** — A configured path that does not exist, is not a git repo, or whose `git` call fails
  is **skipped with a counted warning, never fatal** — the same tolerance rule the ingest
  parser follows (`architecture.md` §8). A missing config repo must not break collection.
- **B8** — Every `git` invocation is read-only and passes `--no-optional-locks` (F3), runs with
  a timeout, and never writes into the repo. The collector must keep working under
  `ProtectHome=read-only`.
- **B9** — `sync_windows` is idempotent: running it twice with no git changes produces
  identical table contents apart from `observed_at`.
- **B10** — Cost is bounded by F2 (14 ms). No caching, no incremental walk — a wholesale
  rebuild each run is what makes the table self-healing after a rebase.

## 4. Decisions

- Separate table, joined by time range, never columns on `messages` — see
  [ADR-0002](../../docs/tracker-increment-2/0002-harness-windows-table-not-message-columns.md).
  F5 is the reason: there is no migration mechanism to add columns with.
- First-parent + committer date + sticky dirty — see
  [ADR-0003](../../docs/tracker-increment-2/0003-first-parent-committer-date-and-sticky-dirty.md).
  Reflog was rejected: it expires and does not cover the existing corpus.
- Windows are per-repo; there is deliberately no stored composite fingerprint id — see
  [ADR-0001](../../docs/tracker-increment-2/0001-fingerprints-annotate-experiments-compare.md).
- `SCHEMA_VERSION` goes to 2 even though `CREATE TABLE IF NOT EXISTS` needs no migration: the
  version is what tells a future reader which shape a store is at.
- Repo list as a `Settings` field rather than a DB table — it matches how every other path is
  already configured (F7) and keeps one source of truth.

## 5. Verify commands

```bash
cd ~/Projects/local-agent-tracker
.venv/bin/pytest -q                                    # whole suite, including new tests
.venv/bin/pytest -q tests/test_harness_windows.py      # this task's tests
.venv/bin/tracker config                               # shows harness_repos
.venv/bin/tracker collect --quiet && .venv/bin/tracker doctor   # exits 0
```

New tests go in `tests/test_harness_windows.py`, using the autouse `isolated_env` fixture
(F9). Build throwaway git repos under `tmp_path` with real `git init` / `git commit` calls —
including a merge commit, a rebased commit, and a dirty working tree — rather than mocking
`git`; the leaks in F1 are exactly what needs pinning.

## 6. Acceptance criteria

- [ ] **A1** — `harness_windows` exists after `tracker db init`, and `schema_version` is `2`.
- [ ] **A2** — Against the real repos, `sync_windows` writes 113 rows (36 + 71 + 6 per F1),
      one open window per repo.
- [ ] **A3** — A test proves contiguity: for each repo, every window's `to_epoch_ms` equals the
      next-newer window's `from_epoch_ms`, and exactly one window has `to_epoch_ms IS NULL`.
- [ ] **A4** — A test proves stickiness: sync with a dirty tree, then sync again with it clean,
      and the window is still `dirty = 1` with its original `dirty_first_seen`.
- [ ] **A5** — A test proves the merge/rebase rule: a repo with a merged side branch produces
      windows only for first-parent commits, dated by committer date.
- [ ] **A6** — A test proves tolerance: a configured path that is missing or not a git repo
      leaves `collect` succeeding with a counted warning.
- [ ] **A7** — A test proves UTC normalization: a commit made in a non-UTC offset stores a
      `from_ts` ending in `Z` whose `from_epoch_ms` matches.
- [ ] **A8** — A test proves idempotency: two consecutive syncs leave identical rows apart from
      `observed_at`.
- [ ] **A9** — `pytest -q` passes in full and `tracker doctor` exits 0.

## 7. Out of scope / constraints

- **No reporting, no CLI reporting flags, no dashboard.** `tracker report --by-harness` is
  task 03; do not add it here.
- **Do not touch the `messages` table** — no new columns, no rewrite, no backfill pass. This is
  the central constraint (ADR-0002).
- **Do not write into the config repos.** No `git status` without `--no-optional-locks`, no
  fetch, no checkout, no index refresh.
- Do not add a stored composite fingerprint id or a `fingerprints` table — `architecture.md`
  §4.2 sketches one, and ADR-0001 supersedes it.
- Do not read or store any commit content beyond sha, committer date and subject.
- No new runtime dependencies. `git` is invoked via `subprocess`; the project's deps are
  `pydantic`, `pydantic-settings`, `rich`, `httpx` only.
