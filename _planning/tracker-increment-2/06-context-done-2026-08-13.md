# Fix rollup recompute scope — contract

**Task source:** task-to-spec interview (2026-08-13), task 06 in `_planning/tracker-increment-2/00-INDEX.md`
**Path:** substantial (full chain)
**Status:** Done

## 0. Measured facts

- **F1** — `rebuild_sessions(conn, *, now: str, since_epoch_ms: int | None = None) -> int`
  (`tracker/derive/rollups.py:90-97`). Its only production caller is `tracker/cli.py:181`
  (import) / `:209` (call). *(read)*
- **F2** — The recompute itself is correct. `rollups.py:19-87` is one
  `INSERT INTO sessions … SELECT … GROUP BY … ON CONFLICT (agent, session_id) DO UPDATE SET
  <col> = excluded.<col>`, writing **23 of `sessions`' 24 columns** (all but `shipped_at`).
  There is no increment or accumulate anywhere in the repo. **The bug is scope, not arithmetic.**
- **F3** — The scope filter is `recent.ts_epoch_ms >= :since` (`rollups.py:102-110`), and
  `:since` is `now − timedelta(days=2)` (`tracker/cli.py:205`). That selects Sessions by
  **transcript timestamp**, not by what the run ingested.
- **F4** — `rollups.py:19` is the **only** writer of `sessions` anywhere in `tracker/`. The
  ingest path never creates a Session row (`pipeline.py:290-300` calls only `upsert_messages`,
  `upsert_tool_calls`, `upsert_subagent_runs`). A Session missed by the filter therefore has
  **no row at all**, not a stale one. *(grep for INSERT/UPDATE/REPLACE/DELETE on `sessions`)*
- **F5** — `messages.ingested_at TEXT NOT NULL` exists (`tracker/db/schema.py:97`, table is
  `STRICT`). It is written as `datetime.now(tz=timezone.utc).isoformat()` computed **once per
  file**, not per row (`pipeline.py:45-46,264,291` → `normalize/models.py:168`).
- **F6** — `upsert_messages` is `ON CONFLICT (dedup_key) DO NOTHING`
  (`tracker/db/store.py:122-128`, ADR-0005 first-write-wins), so `ingested_at` is a genuine
  first-ingest marker: re-ingesting a Message never rewrites it.
- **F7** — **No index covers `ingested_at`.** The seven indexes at `schema.py:101-109` cover
  `ts_epoch_ms`, `(agent, ts_epoch_ms)`, `(model, ts_epoch_ms)`,
  `(agent, session_id, ts_epoch_ms)`, `provider_msg_id`, and two partial indexes.
- **F8** — **`--full-rebuild` does not rebuild the store.** It is never passed to `collect()`
  (`cli.py:192-199`; `pipeline.py:164-172` has no such parameter), never resets a Watermark, and
  never re-reads a transcript. It does exactly two things (`cli.py:203-213`): sets
  `since_epoch_ms=None` so the rollup covers every Session, and flips
  `backfill_latency(only_null=False)`.
- **F9** — There is **no rollup-only path**. No `derive`, `rollup` or `rebuild` subcommand
  exists; `rebuild_sessions` is reachable only through `tracker collect`. Full subcommand list
  (`cli.py:17-100`): `config`, `db init`, `collect`, `report`, `status`, `doctor`,
  `experiment {start,stop,list,report}`, `pricing {show,update}`.
- **F10** — The `doctor` rollup check drives `FROM sessions s JOIN messages m`
  (`tracker/report.py:208-217`). An inner join from `sessions` yields nothing for a Session that
  was never inserted, so **the check cannot see F4's failure mode**.
- **F11** — Live store, 2026-08-13, read-only (`mode=ro&immutable=1`): 41,743 Messages;
  **`sessions` holds 421 rows against 458 distinct message-grain Sessions**. 4 Rollups are stale
  ($419.69) and **37 Sessions have no Rollup row** ($1,211.33).
  `SUM(messages.cost_usd)` = **$5,514.77** vs `SUM(sessions.cost_usd)` = **$3,883.74** —
  a **$1,631.03** gap. All 41 defective Sessions have their newest Message outside the 2-day
  window; all 20 Sessions inside it are correct. The correlation is exact.
- **F12** — **This is not a regression.** `git log --follow` on both `rollups.py` and `cli.py`
  returns exactly one commit (`251b099`, 2026-07-27); neither file has changed since.
  `ingest_runs` records three runs ever — 07-28, 07-29, 08-13 — and the first two were close
  enough that no Session ever gained Messages across a >2-day gap. **The trigger was new input,
  not new code.**
- **F13** — The incremental branch is **completely untested**. `grep -r since_epoch_ms tests/`
  returns **zero hits**; all six call sites
  (`tests/test_pipeline_idempotency.py:470,489,495,518,585` + import at `:42`) pass `now=` only,
  taking the full-rebuild branch (`rollups.py:98-100`, `where = ""`).
  `test_rollups_are_stable_across_a_second_recompute` (`:484`) recomputes twice over an
  unchanged Message set — it tests determinism, not coverage.
- **F14** — Test baseline: `pytest -q` → **250 passed, 3 skipped**.
- **F15** — `messages` is never migrated: `SCHEMA_VERSION = 1` and `migrate()` is
  `CREATE TABLE / CREATE INDEX … IF NOT EXISTS` only. **New indexes are free** (all seven at
  `schema.py:101-109` already use `IF NOT EXISTS`); new *columns* are not.
- **F16** — `backfill_latency` does **not** share this bug: it filters
  `WHERE latency_ms IS NULL` (`tracker/derive/latency.py:25-32`), not a time window, so newly
  inserted rows are always computed. Its own docstring (`:27-31`) records a different weakness —
  a row inserted *before* an already-processed row leaves the successor's stale non-NULL latency
  uncorrected until `only_null=False`.
- **F17** — The schema comment at `schema.py:111-112` claims the Rollup is "fully recomputed
  from `messages` for touched sessions each run". **That is false today** — "touched" is exactly
  what F3 gets wrong.
- **F19** — **All 41,910 Messages in the live store spell `ingested_at` with a `+00:00` offset**
  (e.g. `2026-07-26T22:48:21.453351+00:00`); the spelling is uniform, zero rows use `Z`.
  By contrast the existing test module uses `Z`-spelled constants (`NOW = "2026-07-26T00:00:00Z"`,
  `rebuild_sessions(conn, now="2026-07-27T00:00:00Z")` at `tests/test_pipeline_idempotency.py:495`).
  Under raw TEXT comparison `+00:00` sorts **before** `Z` for the same instant.
  *(measured: `GROUP BY substr(ingested_at,-6)`)*
- **F20** — The live-store figures drift continuously because this machine generates its own
  transcripts. F11 measured 458 Sessions / $5,514.77; hours later, with **no timer armed**, the
  same queries read 459 / $5,529.97. Acceptance must assert equalities, never absolutes.
- **F21** — Verified 2026-08-13 by running both queries read-only against the live store: the
  **new** message-grain check reports **41** violations where the **old** `FROM sessions` check
  reports **4**. The §5 acceptance heredoc also runs correctly against the WAL store with
  `mode=ro` alone, failing on its assert rather than on a connection error.
- **F18** — Task 01 is archived at
  `_planning/tracker-increment-2/01-context-blocked-2026-08-13.md`. Two of its claims are
  falsified: its **B3** asserts a doctor failure "means ingest regressed against real data"
  (refuted by F12), and its **§7** bans `--full-rebuild` to protect the store (refuted by F8 —
  the flag does not touch the store).

## 1. Goal

A Session's Rollup is recomputed whenever a Collector Run ingests Messages into it, however old
those Messages are — and `tracker doctor` exits 0 on the live store with all seven checks
passing, including a check that can now see a missing Rollup row.

## 2. Interfaces

| File | Change |
|---|---|
| `tracker/derive/rollups.py` | `rebuild_sessions`: replace the `since_epoch_ms: int \| None` keyword with **`since_ingested_at: str \| None = None`** — the `= None` default is **required**, so the five existing `rebuild_sessions(conn, now=…)` call sites stay legal and keep taking the full-rebuild branch. The `{where}` predicate at `:102-110` becomes `recent.ingested_at >= :since`. Update the docstring — it currently says "sessions with recent activity". |
| `tracker/cli.py` | `_cmd_collect`: delete the `timedelta(days=2)` cutoff (`:205`). Capture `run_started_at = datetime.now(tz=timezone.utc).isoformat()` **before** `collect(...)` is invoked (`:192-199`) and pass it as `since_ingested_at`. `--full-rebuild` still passes `None`. |
| `tracker/db/schema.py` | Add `CREATE INDEX IF NOT EXISTS idx_messages_ingested ON messages(ingested_at);` alongside the existing seven (F15 makes this free). Correct the false comment at `:111-112` (F17). |
| `tracker/report.py` | The `session rollups agree with the message grain` check (`:208-217`) becomes exactly:<br>`SELECT m.agent, m.session_id FROM messages m LEFT JOIN sessions s ON s.agent = m.agent AND s.session_id = m.session_id GROUP BY m.agent, m.session_id HAVING s.session_id IS NULL OR ABS(COALESCE(s.cost_usd,0) - COALESCE(SUM(m.cost_usd),0)) > 1e-9`.<br>The check's **name string and its note stay byte-identical** — violation count is `len(rows)` (`report.py:235-240`), and the `GROUP BY` is what makes B6's count come out per-Session. |
| `tests/` | New coverage for the incremental branch (F13). Owned by test-designer, not the engineer. |
| `docs/adr/0007-rollup-recompute-scope-keys-on-ingest-provenance.md` | **Already written** during the interview. Do not rewrite. |
| `CONTEXT.md` | **Already written** during the interview: the `Rollup` glossary entry. Do not rewrite. |

**Ordering constraint:** `run_started_at` must be captured before ingest begins, never after.
`ingested_at` is stamped once per file when that file's ingest starts (F5), so it is always
`>= run_started_at`.

**Timestamp spelling is part of the contract (binds BOTH the engineer and the test-designer).**
`since_ingested_at` is a `datetime.now(tz=timezone.utc).isoformat()` string — it ends in
**`+00:00`**, never `Z`. It is compared against `messages.ingested_at` as **raw TEXT**, with no
parsing, normalization, or validation on either side; that is what keeps
`idx_messages_ingested` usable. **Any fabricated `ingested_at` value in a test fixture must use
the same `+00:00` spelling.** This is not stylistic: `'…T10:00:00+00:00' < '…T10:00:00Z'` under
TEXT comparison, so mixing the two spellings inverts the predicate for the same instant and the
failure is silent. The existing test module's `NOW`/`now=` constants are `Z`-spelled (F19) and
are *not* a precedent for `ingested_at` values.

## 3. Behaviors

- **B1 — Scope is ingest provenance.** A Collector Run recomputes exactly the Sessions holding
  at least one Message with `ingested_at >= run_started_at`.
- **B2 — Old Messages in an existing Session must still trigger a recompute.** This is the
  defect: a Session that gains Messages whose transcript timestamps are weeks old must be
  recomputed, and its Rollup must equal the Message grain afterwards.
- **B3 — A Session with no newly ingested Messages must NOT be recomputed.** Steady state stays
  cheap; a no-op run must not rewrite all 458 Rollups. This is what stops the fix from being
  "recompute everything, always".
- **B4 — A Session seen for the first time gets a Rollup row.** F4's missing-row case and F2's
  stale-row case are one behavior, because the statement is an upsert.
- **B5 — `--full-rebuild` keeps its meaning:** `since_ingested_at=None` → no `WHERE` → every
  Session recomputed. Its `backfill_latency(only_null=False)` behavior is unchanged.
- **B6 — `doctor` fails on a missing Rollup row.** A Session present in `messages` with no
  `sessions` row is a violation and must be counted, with the same "N violation(s)" output shape
  as today. Against the current live store this check must report **41**, not 4 (F11) — the
  engineer will see it go from 41 to 0 only after B7.
- **B7 — Remediation is one operational run.** After the fix lands, a single
  `tracker collect --full-rebuild` repairs all 41 defective Sessions in place (F8: no re-ingest,
  no Watermark reset). It also corrects F16's latency drift as a side effect.
- **B8 — Idempotency is preserved.** Re-running `tracker collect` over unchanged data remains a
  no-op, and a second consecutive recompute must produce identical Rollups (ADR-0005).

## 4. Decisions

- **Recompute scope keys on ingest provenance** — [ADR-0007](docs/adr/0007-rollup-recompute-scope-keys-on-ingest-provenance.md).
  The rejected alternative (threading the touched set through `RunStats`) is recorded there.
- **`Rollup` is now ubiquitous language** — see `CONTEXT.md`. Naming the invariant is what stops
  it being re-broken.
- **The doctor fix ships with the scope fix, not after it.** Shipping the recompute alone would
  turn doctor green while it remained blind to 37 of the 41 defects (F10), making this task's own
  acceptance criteria untrustworthy.
- **No new CLI surface for remediation.** `--full-rebuild` already does exactly what is needed
  (F8); a `rebuild-rollups` subcommand would be new surface to design, test and document for a
  one-off repair.
- **`backfill_latency` is left alone** (F16). Different mechanism, already documented, and B7
  repairs its data for free. Its own task only if it recurs after remediation.
- **Path is substantial, not small,** despite a small diff — F13 means the tests are the whole
  point, and they must be written from this contract by test-designer rather than by the
  engineer alongside its own fix.

## 5. Verify commands

**The absolute numbers in F11 are a moving target — do not assert on them.** This machine
generates transcripts continuously, so grain and total cost grow between any two runs. Measured
drift: F11 recorded 458 / $5,514.77 on 2026-08-13; hours later the same query read 459 /
$5,529.97 with no timer armed. **Every check below asserts an equality or a relation, never a
frozen figure.**

```bash
cd ~/Projects/local-agent-tracker

# --- unit + regression suite (must include the new incremental-branch coverage) ---
.venv/bin/python -m pytest -q          # expect >= 250 passed, 3 skipped (F14 baseline + new tests)

# --- BEFORE remediation: the new check must see the whole defect (B6) ---
.venv/bin/tracker doctor               # expect exit 1, 6/7, with a violation count that is
                                       # >= 41 and strictly greater than the 4 the old check
                                       # reported. Verified 2026-08-13: new=41, old=4.

# --- remediation, once, after the fix lands (B7) ---
.venv/bin/tracker collect --full-rebuild

# --- the invariant, on the real store ---
.venv/bin/tracker doctor               # must exit 0, 7/7 checks

# --- the grain must agree, with no Session missing a Rollup (B4/B6) ---
# Verified 2026-08-13 that this connection string works against the WAL store and fails
# on the assert (not on a connection error) while the defect is present.
.venv/bin/python -c "
import os, sqlite3
db = os.path.expanduser('~/.local/share/local-agent-tracker/tracker.db')
c = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
rows  = c.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]
grain = c.execute('SELECT COUNT(*) FROM (SELECT DISTINCT agent, session_id FROM messages)').fetchone()[0]
m = c.execute('SELECT ROUND(SUM(cost_usd),2) FROM messages').fetchone()[0]
s = c.execute('SELECT ROUND(SUM(cost_usd),2) FROM sessions').fetchone()[0]
print(f'sessions={rows} grain={grain} messages_cost={m} sessions_cost={s}')
assert rows == grain, f'{grain-rows} Sessions have no Rollup row'
assert abs(m-s) < 0.01, f'cost gap {round(m-s,2)}'
print('OK')"                           # expect the two numbers equal, the two costs equal, OK

# --- the index exists on the live store (A8) ---
.venv/bin/python -c "
import os, sqlite3
db = os.path.expanduser('~/.local/share/local-agent-tracker/tracker.db')
c = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
names = [r[0] for r in c.execute(\"SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='messages'\")]
print(names); assert 'idx_messages_ingested' in names; print('OK')"

# --- idempotency (A9) ---
.venv/bin/tracker collect              # NOT --quiet: the run summary must be visible
.venv/bin/tracker doctor               # must still exit 0, 7/7
```

**Why B3 is not checked here.** "A second run rewrites 0 Rollups" is only true on a quiet
machine; this one ingests its own transcripts continuously, so a second `collect` legitimately
recomputes the Sessions it just ingested. B3 is proven by **A2's unit test** under controlled
fixtures, not against the live store.

## 6. Acceptance criteria

- [ ] **A1** — A test proves B2: a Session gains Messages with **old** transcript timestamps in
      a later run, the rollup runs with a non-`None` window, and the Rollup then equals the
      Message grain. **The test must discriminate the fix, not the rename:** an implementation
      that accepts the new keyword but keeps the old `ts_epoch_ms` predicate must still fail it
      on the grain assertion. (Against today's unmodified code it raises `TypeError` — expected
      in test-first, and not on its own evidence that the test covers the bug.)
- [ ] **A2** — A test proves B3: a run that ingests nothing recomputes no Rollup.
- [ ] **A3** — A test proves B6: `doctor`'s rollup check counts a Session that has Messages but
      no `sessions` row.
- [ ] **A4** — `pytest -q` passes, with no fewer than the F14 baseline of 250 passed / 3 skipped.
- [ ] **A5** — `tracker doctor` exits 0 with all seven checks passing on the live store.
- [ ] **A6** — On the live store, `sessions` row count **equals** the distinct message-grain
      Session count, and `SUM(sessions.cost_usd)` **equals** `SUM(messages.cost_usd)` to the
      cent. Assert the equalities, never the absolute figures (see §5's drift note).
- [ ] **A7** — `rollups.py` contains no reference to `ts_epoch_ms` in its scope predicate, and
      `cli.py` contains no `timedelta(days=2)`.
- [ ] **A8** — Two parts: `schema.py:111-112`'s comment describes what the code now does (F17),
      **and** `idx_messages_ingested` is present in `sqlite_master` on the live store (§5's index
      command), not merely in the `schema.py` source.
- [ ] **A9** — After remediation, a second consecutive `tracker collect` leaves `doctor` at
      exit 0 and A6's equalities holding (B8) — idempotency intact.
- [ ] **A10** — Before remediation, the new `doctor` check reports strictly more violations than
      the old one did (verified 2026-08-13: 41 vs 4). This is what proves the check stopped being
      blind to missing Rollup rows, and it can only be observed **before** B7 repairs the store.

## 7. Out of scope / constraints

- **Do not delete or rebuild the store.** `tracker collect --full-rebuild` is explicitly
  **permitted** here and is the required remediation (B7) — F8 establishes it neither re-reads
  transcripts nor resets Watermarks. Task 01's §7 ban rested on a false belief (F18) and does not
  apply. Still no `tracker db init` on the live store, and no deletion.
- **Do not fix `backfill_latency`** (F16).
- **Do not add a CLI subcommand.**
- **Do not add columns to `messages`** (F15). An index is fine; a column is not.
- **Do not arm the timer, and do not write `docs/validation-2026-08-13.md`.** Those are task 01's
  A5/A6/A8; 01 resumes against its archived contract once doctor is green.
- **Do not rewrite `docs/adr/0007-*.md` or the `Rollup` entry in `CONTEXT.md`** — both were
  written during the interview and are already durable. `CONTEXT.md` also carries unrelated
  uncommitted edits that predate this task; leave them alone.
- **Do not edit the archived task 01 contract.** Its falsified B3 and §7 are recorded here as
  F18 and will be corrected when 01 resumes.
- **Accepted risk:** `ingested_at` is stamped once per *file* (F5), so all Messages from one file
  share a timestamp. This is harmless for a `>=` scope test but means the column cannot be used
  for per-Message ordering.
- Postgres shipping stays untouched; `sessions.shipped_at` is the one column the Rollup does not
  write (F2) and must stay that way.

---

## 8. Checkpoint (harness run 2026-08-13)

**Outcome: DONE.** All ten acceptance criteria pass. `tracker doctor` exits 0 on the live store,
which unblocks task 01.

### 8.1 Acceptance criteria

| # | Result | Evidence |
|---|--------|----------|
| A1 | **PASS** | `test_a_session_that_gains_old_messages_is_recomputed` — fixture is old by transcript time (2026-06-01), new by ingest time, with a differing token vector so a stale Rollup cannot coincidentally match |
| A2 | **PASS** | `test_a_run_that_ingests_nothing_recomputes_no_rollup` |
| A3 | **PASS** | `test_doctor_counts_a_session_with_no_rollup_row` + a 1/2/3-Message case pinning per-Session (3) not per-Message (6) counting |
| A4 | **PASS** | `292 passed, 3 skipped` — F14 baseline of 250 intact, +42 new |
| A5 | **PASS** | `tracker doctor` 7/7, exit 0 |
| A6 | **PASS** | `sessions=460 grain=460`, both cost sums equal (last read $5,562.05) |
| A7 | **PASS** | `rollups.py` keeps `ts_epoch_ms` only at `:35` (`MAX-MIN` duration arithmetic); no `timedelta(days=2)` in `cli.py` |
| A8 | **PASS** | comment at `schema.py:112-113` corrected; `idx_messages_ingested` present in `sqlite_master` |
| A9 | **PASS** | second `collect` → doctor still 0, equalities hold |
| A10 | **PASS** | pre-remediation: new check **41** violations vs old check **4** |

### 8.2 Test loop

**One turn, green.** Engineer stayed at AI-RANK `default` (claude-sonnet-5); no promotion, because
no failure signature ever repeated. Tests went 34 red (all
`TypeError: unexpected keyword argument 'since_ingested_at'`, the intended test-first red) → 0 red.

### 8.3 Measured results

- **B7 remediation cost 456 ms**, scanning 1,009 files and reading **17**. This confirms F8
  empirically: `--full-rebuild` is derive-only, not a re-ingest. Task 01 §7's ban was unfounded.
- **B3 proved itself in production:** the second plain `collect` ingested 2 Messages and wrote
  `sessions=1`, not 460 — steady state stays cheap, which is exactly what the 2-day window was
  failing to do.
- **F20 kept being right.** Live figures moved three times during this run (458 → 459 → 460
  Sessions; $5,514.77 → $5,529.97 → $5,562.05) with no timer armed. Asserting equalities rather
  than absolutes was load-bearing, not pedantry.

### 8.4 Review + lint

Reviewer (opus/high) found **no test-gaming**: no magic constants, no input special-casing, and it
verified the highest-risk line — `cli.py:191` captures `run_started_at` before `open_db` and
`collect(...)`. Four findings were fixed in a second pass:

1. **`cli.py:191` had zero coverage.** All 37 tests called `rebuild_sessions` directly with
   fabricated `ingested_at`; nothing imported `tracker.cli`. Moving that line below `collect(...)`
   would have kept 287/287 green while the store silently regressed. Now pinned by three tests
   (`TestRunStartedAtIsCapturedBeforeIngest`) that drive `cli.main(["collect","--quiet"])`
   end-to-end and **do not fabricate `ingested_at`** — the pipeline's real stamp is compared
   against the CLI's real window, the only test that exercises the two clocks together. Verified
   discriminating: with the assignment moved, all three fail on assertions
   (`'sessions' holds 0 row(s), the grain holds 2`) while the other 12 stay green.
2. **A vacuous security assertion.** `0 <= written <= 3` was satisfied by the exact fail-open
   implementation it existed to catch. Tightened to `== 0`; now fails `assert 3 == 0` under a
   forced fail-open branch.
3. **The `>=` boundary was unpinned** — `>` would have passed all 37 tests. Now parametrized over
   whole-second and microsecond `+00:00` spellings, pinning both the inclusive and the narrow side.
4. **Stale `--full-rebuild` help text** said "not just recent ones"; "recent" is the concept this
   task deleted.

**Lint: nothing to run and nothing expected.** The project has never configured a linter — no
`[tool.ruff]`/`[tool.black]`/`[tool.flake8]` in `pyproject.toml`, no `.ruff.toml`/`setup.cfg`/
`.flake8`/`tox.ini`, and the `dev` extra is pytest only. Adding lint gating is its own task.

### 8.5 Files changed

| file | new/update | what |
|---|---|---|
| `tracker/derive/rollups.py` | update | scope predicate → `recent.ingested_at >= :since`; keyword → `since_ingested_at: str \| None = None`; docstring |
| `tracker/cli.py` | update | capture `run_started_at` before ingest; delete the 2-day cutoff; help text |
| `tracker/db/schema.py` | update | `idx_messages_ingested`; corrected the false rollup comment |
| `tracker/report.py` | update | doctor check drives `FROM messages LEFT JOIN sessions` |
| `tests/test_rollup_recompute_scope.py` | new | 15 tests — functional scope + CLI ordering pin + boundary |
| `tests/test_rollup_scope_security.py` | new | 27 tests — SQL injection (1st/2nd order), scope-widening, canary |
| `docs/adr/0007-…-ingest-provenance.md` | new | the decision, rejected alternative, consequences |
| `CONTEXT.md` | update | `Rollup` glossary entry |
| `.gitignore` | update | ignore `test-plan.md` / `test-result.md` harness artifacts |

### 8.6 Deviations & residual risks

- **Deviation:** four review fixes were made after the loop went green (§8.4). All are test or
  help-text changes; no behavior changed.
- **Residual gap, recorded in ADR-0007:** a run ingesting only tool-result lines leaves
  `tool_call_count`/`tool_error_count` stale, and `doctor` compares `cost_usd` only, so it cannot
  see it. Contract-compliant (B1 scopes on Message provenance) but real. Follow-up.
- **Follow-up:** `tests/test_schema.py:62,144,162,179` spell `ingested_at` with `Z`. Impact today
  is zero (those tests never call `rebuild_sessions`), but the durable fix is a `tests/_codescan.py`
  rule banning `Z`-suffixed `ingested_at` fixtures — not a four-line edit.
- **Risk:** the structural ordering pin is string-anchored on `run_started_at =` and `= collect (`.
  A rename breaks it; its failure text says "re-anchor, do not delete".
- **Process hazard observed:** a test worker perturbed `tracker/cli.py` to prove discrimination
  while the engineer was editing the same file. Both changes survived — verified independently
  after the fact, not taken on report — but concurrent perturbation of shared source is a real
  hazard of this pattern.
- **Docs-sync gate: not met.** No component, boundary or dependency was added, removed, renamed or
  re-wired, and neither `architecture.md` nor `README.md` asserts anything this change falsified.
- **Durable context: captured** — ADR-0007 and the `Rollup` glossary entry, both written during the
  interview and shipped with the code.
- **/tmp rank-state cleaned:** yes.
