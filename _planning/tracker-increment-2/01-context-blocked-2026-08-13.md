# Operationalize collection — contract

**Task source:** task-to-spec interview (2026-08-13), from `_planning/tracker-increment-2/01-operationalize-collection.md`
**Path:** small (fast path)
**Status:** BLOCKED at B3 — `tracker doctor` exits 1 (see checkpoint §8)
**AI-RANK:** enabled; runtime=claude, engineer started and stayed at id=default
(claude-sonnet-5 / medium); no promotion (no repeated test-loop signature)

## 0. Measured facts

- **F1** — The timer has never been installed. `systemctl --user list-timers agent-tracker.timer`
  lists 0 timers; `~/.config/systemd/user/agent-tracker.*` does not exist. *(verified 2026-08-13)*
- **F2** — The store is stale. `~/.local/share/local-agent-tracker/tracker.db` last written
  2026-07-29 13:24; newest message `2026-07-29T16:22:21.563Z`. *(stat + store query)*
- **F3** — Store contents: 26,663 messages (22,929 claude-code, 3,734 pi), 401 sessions,
  46,866,432 bytes, `schema_version = 1`.
- **F4** — Unit files exist in-repo, never executed: `systemd/agent-tracker.service`
  (`Type=oneshot`, `ExecStart=/usr/bin/flock --nonblock %t/agent-tracker.lock
  %h/Projects/local-agent-tracker/.venv/bin/tracker collect --quiet`) and
  `systemd/agent-tracker.timer` (`OnCalendar=*:0/5`, `OnBootSec=2min`, `Persistent=true`,
  `RandomizedDelaySec=30`).
- **F5** — The sandbox is strict and unproven: `ProtectHome=read-only`, `ProtectSystem=strict`,
  `ReadWritePaths=%h/.local/share/local-agent-tracker`, `MemoryMax=512M`,
  `NoNewPrivileges=true`, `PrivateTmp=true`, `MemoryDenyWriteExecute=true`.
- **F6** — From `docs/validation-2026-07-26.md`: cold backfill of 1,197 files / 513 MB took
  **12.6 s at 125 MB peak RSS**; steady-state run is 82 ms.
- **F7** — **The backlog is ~half a cold backfill.** 325 claude-code transcripts and 6 pi session
  files are newer than the Jul 29 watermark, ~244 MB total; `~/.pi/agent/run-history.jsonl` is
  unchanged since Jul 20. Against F6 this is a **~10 s job, not a 240 s risk** — the spec's
  premise that a two-week backlog may exceed the budget is false.
  *(measured: `find -newermt '2026-07-29 16:22' -printf '%s\n' | awk`)*
- **F8** — There is no second budget. `Settings.max_files` defaults to `0` = unlimited
  (`tracker/config.py:60`); only `max_seconds` (240) can force `partial = 1`.
  `--max-seconds 0` is unbounded (`tracker/ingest/pipeline.py:177,188`).
- **F9** — **`doctor` cannot fail on new models.** All seven `DOCTOR_CHECKS`
  (`tracker/report.py`) are structural; the pricing one asserts
  `cost_source='unknown' ⇒ cost_usd IS NULL`, which an unpriced row satisfies by construction.
- **F10** — Pricing baseline: active snapshot is `pricing-2026-07-26.json`; the store holds
  **1 unpriced row in 26,663** (`deepseek/deepseek-v4-flash`). pi rows price as `reported`
  (3,733), claude-code rows as `derived` (22,853), so only claude-code depends on the snapshot.
- **F11** — systemd is **255**, so `systemctl show -p MemoryPeak` is available; peak RSS for a
  unit-run collect is directly observable.
- **F12** — Test baseline is green: `pytest -q` → **250 passed, 3 skipped in 2.55 s**.
- **F13** — README self-contradicts: line 28 states the 513 MB cold backfill takes ~12 s, while
  lines 58–59 warn the 240 s budget is "not [for] a cold start". The warning is unfounded by the
  README's own number, and is the origin of the shell-first install ordering.

## 1. Goal

The collector runs unattended on its 5-minute timer under the F5 sandbox, with the sandbox
proven against real work rather than an idle run, and the store carries no gap between
2026-07-29 and now.

## 2. Interfaces

This task operates on the machine, plus two documentation files. No executable code changes.

| Artifact | Change |
|---|---|
| `~/.config/systemd/user/agent-tracker.service` | created, copied verbatim from `systemd/agent-tracker.service` |
| `~/.config/systemd/user/agent-tracker.timer` | created, copied verbatim from `systemd/agent-tracker.timer` |
| `~/.local/share/local-agent-tracker/tracker.db` | caught up in place; never deleted or rebuilt |
| `README.md` (~lines 48–59) | warning corrected, sandboxed first-run documented (B7) |
| `docs/validation-2026-08-13.md` | created (B6) |
| `systemd/agent-tracker.service` | **only if** the sandbox blocks a legitimate operation (B5) |

**Ownership:** if the sandbox must be relaxed, the **repo** unit is edited and reinstalled by
copy. Never hand-edit the installed copy — it would silently diverge from the repo.

## 3. Behaviors

- **B1 — The catch-up runs inside the sandbox, not from a shell.** Install the units, then
  `systemctl --user start agent-tracker.service` **before** the timer is enabled. This is the
  inversion of the source spec: it puts the one run that does real work (F7: 325 files, 244 MB,
  WAL churn) inside `ProtectHome=read-only` and under `MemoryMax=512M`, which is precisely the
  condition F5 leaves unproven. There is no `flock` contention because the timer is not yet
  armed, and the unit's default 240 s budget covers a ~10 s job (F6+F7).
- **B2 — A partial run is not a failure.** If `partial = 1`, start the unit again; ingest is
  idempotent (ADR-0005). Only if repeated sandboxed runs cannot drain the backlog does the
  fallback apply: `.venv/bin/tracker collect --max-seconds 0 --progress` from a shell,
  recorded as such in B6.
- **B3 — After catch-up, `tracker status` reports a `latest message` within hours of now and
  `tracker doctor` exits 0 with all seven checks passing.** A doctor failure blocks the task:
  per F9 it cannot be caused by new models, so it means ingest regressed against real data.
- **B4 — Unpriced rows are triaged by model-id shape, not counted** (ADR-0006). Enumerate
  `SELECT model, COUNT(*) FROM messages WHERE cost_source='unknown' GROUP BY model`.
  A `NULL` / empty / `<missing>` model id **blocks** the task — model-id extraction regressed
  against transcripts the parser has not seen. A real, newly released model id **does not
  block**: it is the expected ADR-0004 outcome of a snapshot stale since 2026-07-26, and is
  recorded as a finding seeding a separate pricing-refresh task.
- **B5 — The sandbox must be observed working.** `systemctl --user status agent-tracker.service`
  shows `status=0/SUCCESS`, and `journalctl --user -u agent-tracker.service` is free of
  `Read-only file system`, `Permission denied`, and OOM-kill lines. If the sandbox does block
  something, fix `systemd/agent-tracker.service` in the repo with the narrowest possible
  relaxation (e.g. one added `ReadWritePaths=`), reinstall, re-verify. Never disable
  `ProtectHome` or `ProtectSystem` wholesale.
- **B6 — One real timer fire must be observed.** After `enable --now`, wait up to 5 min 30 s
  (5 min cadence + `RandomizedDelaySec=30`) and confirm a timer-spawned invocation completed
  `0/SUCCESS`. The manual start of B1 cannot prove this: only a real fire exercises
  `OnCalendar`/`Persistent` parsing and arming, `flock`'s `%t` path under a timer-spawned unit,
  and execution with no login shell attached. This run will be a ~82 ms no-op — that is
  expected and does not weaken the evidence.
- **B7 — Record the outcome in `docs/validation-2026-08-13.md`**, following the shape of
  `docs/validation-2026-07-26.md`: rows ingested, wall clock, `MemoryPeak` from
  `systemctl show` (F11), the timer's first fire, the B4 unpriced enumeration, and any unit
  change made. The interesting result is the one that disagrees with F6/F7.
- **B8 — Correct the README.** Replace the unfounded 240 s warning (F13) and document
  `systemctl --user start` as the way to prove the sandbox before arming the timer. ~6 lines,
  documentation only.

## 4. Decisions

- **Sandboxed catch-up, inverting the source spec's shell-first order.** A shell run proves
  nothing about F5 and would spend the backlog, leaving the sandbox exercised only by an 82 ms
  idle run. Rejected alternatives: shell-first (gives live `--progress` and a directly readable
  failure instead of journal archaeology, and separates "is ingest correct" from "does the
  sandbox work" — but never stresses F5); and both-in-sequence (the sandboxed re-run is a no-op
  once the shell run has drained the backlog, so it buys no extra evidence).
- **Unpriced triage rule:** ADR-0006, resting on ADR-0004. Not restated here.
- **Idempotency:** ADR-0005 is what makes B2's "just start it again" safe.
- Task 01 is first because every later task in `_planning/tracker-increment-2/` is validated
  against the store's real contents. Harness windows spanning a two-week hole, or a dashboard
  rendered from data stopping on 2026-07-29, would both look correct and be wrong.
- **README correction is in scope, architecture.md is not.** The README repair is the same
  falsified-docs fix the docs-sync gate would force anyway; `architecture.md` is left alone
  because task 03 already owns an edit to it and two tasks should not touch one file.

## 5. Verify commands

```bash
cd ~/Projects/local-agent-tracker

# --- install (B1) ---
mkdir -p ~/.config/systemd/user
cp systemd/agent-tracker.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload

# --- catch-up, sandboxed (B1/B2) ---
systemctl --user start agent-tracker.service
systemctl --user show agent-tracker.service -p Result -p ExecMainStatus -p MemoryPeak
journalctl --user -u agent-tracker.service --since today --no-pager   # B5: no EROFS/EPERM/OOM

# --- store health (B3/B4) ---
.venv/bin/tracker status     # latest message within hours of now
.venv/bin/tracker doctor     # must exit 0, 7/7 checks
.venv/bin/python -c "
import os, sqlite3
db = os.path.expanduser('~/.local/share/local-agent-tracker/tracker.db')
c = sqlite3.connect(f'file:{db}?mode=ro', uri=True)
for r in c.execute(\"SELECT model, COUNT(*) FROM messages WHERE cost_source='unknown' GROUP BY model ORDER BY 2 DESC\"):
    print(r)"                # B4: baseline is deepseek/deepseek-v4-flash = 1

# --- arm the timer (B6) ---
systemctl --user enable --now agent-tracker.timer
systemctl --user list-timers agent-tracker.timer   # must show a NEXT time
# wait <= 5m30s, then:
systemctl --user show agent-tracker.service -p InvocationID -p Result -p ExecMainStatus
journalctl --user -u agent-tracker.service --since today --no-pager

# --- repo unchanged where it should be (A7) ---
.venv/bin/python -m pytest -q     # expect 250 passed, 3 skipped (F12)
```

## 6. Acceptance criteria

- [ ] **A1** — `tracker status` shows `latest message` after 2026-08-12.
- [ ] **A2** — `tracker doctor` exits 0 with all seven checks passing.
- [ ] **A3** — The catch-up ran through the unit (`systemctl --user start`), not a shell — or,
      if the fallback was needed, B2's reason is recorded in the validation doc.
- [ ] **A4** — No unpriced row has a `NULL` / empty / `<missing>` model id (ADR-0006); the
      enumeration by model is recorded in the validation doc.
- [ ] **A5** — `systemctl --user list-timers agent-tracker.timer` shows an active timer with a
      NEXT fire time.
- [ ] **A6** — At least one **timer-fired** run completed `0/SUCCESS` with no permission or
      OOM lines in its journal.
- [ ] **A7** — `pytest -q` still passes at 250 passed / 3 skipped.
- [ ] **A8** — `docs/validation-2026-08-13.md` exists and records: rows ingested, wall clock,
      `MemoryPeak`, the unpriced enumeration, the timer's first fire, and any unit change.
- [ ] **A9** — README's 240 s warning is corrected and the sandboxed first-run documented.

## 7. Out of scope / constraints

- **No feature work.** No harness windows, no dashboard, no shipper. If ingest turns out to be
  broken against the last two weeks of transcripts, report it — fixing a parser is a separate
  task, not a silent expansion of this one.
- **No pricing refresh.** Refreshing the vendored table is feature work; B4 records the finding
  and stops there.
- **Do not delete or rebuild the store.** The 26,663 existing rows are the baseline every later
  task is validated against; ingest is incremental and idempotent by design. No
  `--full-rebuild`.
- **Do not weaken the sandbox** beyond the narrowest fix that makes a real failure pass (B5).
- **Do not edit `architecture.md`** — task 03 owns it.
- Postgres credentials and the commented `EnvironmentFile=` line in the unit stay untouched —
  the shipper is out of scope for this whole increment.

---

## 8. Checkpoint (harness run 2026-08-13)

**Outcome: BLOCKED at B3.** The collector was installed and caught up successfully
inside the sandbox, but `tracker doctor` fails, so the timer was deliberately left
**un-armed**. Per §7 ("no feature work... fixing a parser is a separate task") the
rollup drift was diagnosed but not fixed.

### 8.1 Acceptance criteria

| # | Result | Evidence |
|---|--------|----------|
| A1 | **PASS** | `tracker status` latest message `2026-08-13T21:11:20.755Z` (was 2026-07-29T16:22:21.563Z) |
| A2 | **BLOCK** | `tracker doctor` exit 1, 6/7 — `session rollups agree with the message grain — 4 violation(s)` |
| A3 | **PASS** | catch-up ran via `systemctl --user start agent-tracker.service`; `partial=0`, single run, no shell fallback |
| A4 | **PASS** | sole unpriced row is `deepseek/deepseek-v4-flash` (real, non-NULL id, `typeof='text'`, count 1 — unchanged from F10). ADR-0006 does not block |
| A5 | **not attempted** | timer left `disabled` / `0 timers listed` because A2 blocks |
| A6 | **not attempted** | depends on A5 |
| A7 | **PASS** | `250 passed, 3 skipped in 2.57s` (exit 0) — matches F12 |
| A8 | **not written** | `docs/validation-2026-08-13.md` needs the B6 timer-fire evidence, which A5 blocks |
| A9 | **PASS** | README warning corrected; sandboxed first run is now in the executable block, not just prose |

### 8.2 Measured results

- Catch-up: **15,080 messages** upserted in **8.3 s** wall clock through the unit
  (`ingest_runs.messages_upserted`; 41,743 − 26,663). `partial=0` in one run.
- This **confirms F7 and falsifies F13**: the backlog was a ~10 s job, not a 240 s risk.
- `MemoryPeak` read `[not set]` on both unit runs — a retention quirk of short-lived
  `Type=oneshot` units without `RemainAfterExit`, **not** a sandbox failure. F11's
  assumption that peak RSS is directly observable did not hold here; no Aug-13 RSS
  figure is claimed anywhere.
- Store after: 41,743 messages / 421 sessions / 70.0 MiB / 1,595 files watermarked.

### 8.3 Sandbox: F5 was right to be unproven (B5)

The first sandboxed start **failed**, exactly the class of defect B1's ordering
exists to catch:

```
flock: cannot open lock file /run/user/1000/agent-tracker.lock: Read-only file system
status=73/CANTCREAT
```

`ProtectSystem=strict` leaves `%t` read-only and the unit whitelisted only
`%h/.local/share/local-agent-tracker`. **A shell-first catch-up would have hidden
this until the timer hit it unattended.**

**Resolution: zero sandbox relaxation.** The first fix added `ReadWritePaths=%t`,
which review correctly flagged as broader than B5's "narrowest possible" — `%t` is
the whole XDG runtime dir (D-Bus, PipeWire, gnupg sockets). That was reverted. The
lock file now lives in the data dir the collector could already write:

- `ExecStart=` lock path `%t/agent-tracker.lock` → `%h/.local/share/local-agent-tracker/collect.lock`
- `ReadWritePaths=%t` removed; the sole remaining entry is the original
  `%h/.local/share/local-agent-tracker`

**The sandbox is therefore byte-identical to F5 — the hole is zero, not merely
narrow.** Re-verified after reinstall: `Result=success`, `ExecMainStatus=0`, journal
free of EROFS/EPERM/OOM, lock created at
`~/.local/share/local-agent-tracker/collect.lock`, nothing written to
`/run/user/1000/` any more. Cost: a stale lock file persists in the data dir between
boots, which is harmless — `flock` locks the inode, not the file's freshness.
Rejected alternative: `RuntimeDirectory=agent-tracker` (idiomatic and narrow, but
still a relaxation). `/tmp` was never an option — `PrivateTmp=true` gives each
invocation its own namespace, so a lock there would provide zero mutual exclusion.

A stale `/run/user/1000/agent-tracker.lock` remains on the machine from the reverted
attempt. It is unused and `/run` is cleared on reboot; left in place deliberately.

### 8.4 Blocker diagnosis (B3) — not fixed, per §7

`tracker doctor` check `session rollups agree with the message grain` fails with 4
violations. All four are `claude-code` sessions that **span the 2026-07-29
watermark** — started before it, received new messages in this catch-up — and in
every case `sessions.cost_usd` < `SUM(messages.cost_usd)`, i.e. the rollup still
holds its pre-catch-up total:

| session_id | rollup | grain | delta | msgs | span |
|---|---|---|---|---|---|
| `6b44aa56-…3db4` | 170.43 | 444.40 | −273.97 | 2623 | 07-26 → 08-03 |
| `e3ca2f87-…c593` | 219.66 | 306.71 | −87.04 | 1845 | 07-27 → 07-31 |
| `e661e3d0-…ce28` | 58.01 | 109.42 | −51.41 | 708 | 07-29 → 07-29 |
| `9087d177-…7fdb` | 14.12 | 21.39 | −7.27 | 144 | 07-29 → 07-30 |

No NULL `cost_usd` is involved, so this is not the unpriced row.

**Root cause (investigated 2026-08-13, read-only).** The rollup is a correct
recompute — `tracker/derive/rollups.py:18-87` is a single
`INSERT … SELECT SUM(…) … ON CONFLICT DO UPDATE SET cost_usd = excluded.cost_usd`,
with no increment anywhere. The defect is in **which** sessions it recomputes.
`tracker/derive/rollups.py:102-110` filters on `recent.ts_epoch_ms >= :since`, and
`tracker/cli.py:203-206` sets `:since` to **now − 2 days**. So the recomputed set is
"sessions holding a Message whose *transcript timestamp* is in the last 2 days" —
**not** "sessions this Collector Run actually ingested". `RunStats`
(`tracker/ingest/pipeline.py:49-68`) counts `messages_upserted` but never records
which `(agent, session_id)` pairs it wrote, so the caller cannot ask. The 2-day
constant is a proxy that holds only while the timer runs continuously; a 15-day
Watermark gap breaks it.

**This is a PRE-EXISTING LATENT BUG, not a regression — B3's inference is wrong.**
`git log --follow` on both `rollups.py` and `cli.py` returns exactly one commit
(`251b099`, 2026-07-27); neither file has changed since. `ingest_runs` shows only
three runs ever (07-28, 07-29, 08-13), and the first two were close enough that no
session ever gained Messages across a >2-day gap. The 08-13 catch-up exercised the
path for the first time. **The trigger was new input, not new code.** B3's claim
that "a doctor failure … means ingest regressed against real data" does not hold and
should be weakened to "means the store is wrong; determine whether ingest changed or
the input shape did."

**Blast radius is ~3× larger than the doctor check reports.** The same filter also
omits sessions *entirely*: `sessions` holds **421 rows against 458** distinct
message-grain sessions. **37 sessions have no rollup row at all, worth $1,211.33** —
on top of the 4 stale rows' $419.69, a **$1,631.03** total gap
(`SUM(messages.cost_usd)` = $5,514.77 vs `SUM(sessions.cost_usd)` = $3,883.74;
verified read-only). The doctor check cannot see the missing 37 because
`tracker/report.py:210-212` drives `FROM sessions s JOIN messages m` — an inner join
from `sessions` yields nothing for a session that was never inserted. **The check
under-reports its own invariant.**

`tracker status` totals from `messages` (`tracker/report.py:154`), so the headline
$5,514.77 is correct. Any consumer reading the session grain — the dashboard in task
04 — would render wrong numbers.

**Untested path.** Grepping `tests/` for `since_epoch_ms` returns zero hits: every
rollup test calls `rebuild_sessions(conn, now=NOW)` with no window, taking the
full-rebuild branch (`rollups.py:98-100`). `test_rollups_are_stable_across_a_second_recompute`
(`tests/test_pipeline_idempotency.py:484`) recomputes twice over an unchanged message
set, both times unfiltered — it tests determinism, not coverage.
`TestDoctor::test_all_invariants_hold_on_a_clean_ingest` (`:578`) full-rebuilds first,
so the filter never participates. This is why A7 is green while the store is wrong.

**Fix shapes (not implemented — separate task).** (a) accumulate the touched
`(agent, session_id)` pairs in `RunStats` and filter on that set — most precise;
(b) filter on `messages.ingested_at` (`tracker/db/schema.py:97`) instead of
`ts_epoch_ms`, passing the run's `started_at` — smallest diff, and stable under
re-ingest because `upsert_messages` is `ON CONFLICT DO NOTHING`
(`tracker/db/store.py:122-128`, ADR-0005 first-write-wins); no index on
`ingested_at`, so it scans 41,743 rows. Either way `--full-rebuild` is the one-off
remediation for existing rows. Corollary worth fixing together: make the doctor check
drive from the message grain (`FROM messages … LEFT JOIN sessions`) so a *missing*
rollup row counts as a violation. No ADR governs recompute scope; ADR-0005:27 covers
attribution only. A new ADR is a reasonable candidate.

### 8.5 Review + lint

Reviewer (opus/high) found the first README attempt was **cosmetic**: it deleted the
false warning and narrated the right ordering in prose placed *after* the code block
that already ran `enable --now`, so the reader's behaviour was unchanged. Also flagged
an absolutist claim contradicted by README:44, and a 2026-07-26 figure presented
inside a "Measured 2026-08-13:" sentence. All fixed in a second engineer pass; the
ordering now lives in the executable block. No linter/formatter applies (docs + unit
config only). Reviewer verified every number against `phaseA-notes.md` — none
unsupported.

### 8.6 Files changed

| file | new/update | what |
|---|---|---|
| `systemd/agent-tracker.service` | update | B5 fix for a real EROFS failure: lock moved to the data dir; **no** sandbox relaxation (see §8.3) |
| `README.md` | update | B8: false 240 s warning removed; sandboxed first run moved into the executable block |
| `~/.config/systemd/user/agent-tracker.{service,timer}` | new | installed verbatim from repo (verified identical) |
| `~/.local/share/local-agent-tracker/tracker.db` | update | +15,080 messages, in place; never deleted or rebuilt |
| `test-result.md` | new | tester output |

`CONTEXT.md` was already modified in the working tree **before** this run; not touched here.

### 8.7 Deviations & residual risks

- **Deviation:** the repo unit was edited (§2 allowed this "only if the sandbox blocks
  a legitimate operation" — it did).
- **Risk:** `MemoryMax=512M` is still unproven against a *cold* backfill; the 8.3 s
  run was ~242 MB of input, not 513 MB.
- **Risk:** the README now documents an `enable --now` step this run never exercised.
- **Not done:** A5, A6, A8 — all downstream of the A2 block.
- **Durable-context capture:** deferred, not skipped. Two items now qualify —
  the `ProtectSystem=strict` / `%t` gotcha and its resolution (§8.3, now closed),
  and the unwritten invariant that rollup recompute scope must key on ingest
  provenance rather than transcript time (§8.4). Both belong in
  `docs/validation-2026-08-13.md` (B7 requires "any unit change made") and, for the
  second, a new ADR — neither can be written until the task unblocks.
- **Follow-up task seeded:** the rollup recompute-scope bug goes to its own
  `task-to-spec` contract. §8.4 is the source material. `_planning/tracker-increment-2/00-INDEX.md`
  updated with the dependency it creates for task 04.
- **Docs-sync gate:** not met — no component, boundary, or dependency was added,
  removed, renamed, or re-wired.
- **/tmp rank-state cleaned:** yes.
