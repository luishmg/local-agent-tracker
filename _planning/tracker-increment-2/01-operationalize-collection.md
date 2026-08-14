# Operationalize collection — spec

**Task source:** grill-to-tasks (_planning/tracker-increment-2/, task 01)
**Path:** small (fast path)
**Depends on:** —
**Status:** Draft

## 0. Measured facts

- **F1** — The systemd timer has never been installed. `systemctl --user list-timers
  agent-tracker.timer` lists 0 timers; `~/.config/systemd/user/agent-tracker.*` does not exist.
- **F2** — The store is stale. `~/.local/share/local-agent-tracker/tracker.db` was last written
  **2026-07-29**; the newest message in it is `2026-07-29T16:22:21.563Z`. Today is 2026-08-13,
  so roughly two weeks of transcripts have never been ingested.
- **F3** — Current store contents: 26,663 messages (22,929 claude-code, 3,734 pi), 401
  sessions, coverage `2026-06-21T16:04:55.489Z` → `2026-07-29T16:22:21.563Z`, 46,866,432 bytes
  on disk, `schema_version = 1`.
- **F4** — The unit files exist in-repo but have never been executed: `systemd/agent-tracker.service`
  (`Type=oneshot`, `ExecStart=/usr/bin/flock --nonblock %t/agent-tracker.lock
  %h/Projects/local-agent-tracker/.venv/bin/tracker collect --quiet`) and
  `systemd/agent-tracker.timer`.
- **F5** — The service sandbox is strict and unproven: `ProtectHome=read-only`,
  `ProtectSystem=strict`, `ReadWritePaths=%h/.local/share/local-agent-tracker`,
  `MemoryMax=512M`, `NoNewPrivileges=true`, `PrivateTmp=true`, `MemoryDenyWriteExecute=true`.
- **F6** — Measured in the 2026-07-26 validation run (`docs/validation-2026-07-26.md`): cold
  backfill of 1,197 files took 12.6 s at 125 MB peak RSS; a steady-state run is 82 ms; the
  default budget is `max_seconds = 240`, sized for incremental runs, not a cold start.
- **F7** — `README.md` already documents the install sequence (copy units → `daemon-reload` →
  `enable --now`) and warns that the backfill must be run manually first.

## 1. Goal

The collector runs unattended on its 5-minute timer under the sandbox, and the store has no
gap between 2026-07-29 and now.

## 2. Interfaces

No code changes are expected. This task operates on the machine, not the repo:

- `~/.config/systemd/user/agent-tracker.service` — copied from `systemd/agent-tracker.service`
- `~/.config/systemd/user/agent-tracker.timer` — copied from `systemd/agent-tracker.timer`
- `~/.local/share/local-agent-tracker/tracker.db` — the store being caught up

If the sandbox turns out to block a legitimate operation (B4), the **unit file in the repo**
is what gets corrected — `systemd/agent-tracker.service` — never a hand-edit of the installed
copy, which would silently diverge from the repo.

## 3. Behaviors

- **B1** — The catch-up ingest runs with an unbounded budget: `tracker collect --max-seconds 0
  --progress`. The default 240 s budget is sized for incremental runs (F6) and a two-week
  backlog may exceed it, which would leave `partial = 1` and a silent gap.
- **B2** — After catch-up, `tracker status` reports a `latest message` within hours of now, and
  `tracker doctor` exits 0 with every check passing. A doctor failure blocks this task —
  it means ingest regressed against real data, not that the check is wrong.
- **B3** — The units are installed by copy (per F7), then `systemctl --user daemon-reload` and
  `systemctl --user enable --now agent-tracker.timer`. `systemctl --user list-timers
  agent-tracker.timer` must then show a NEXT time.
- **B4** — At least one timer-fired run must be observed to succeed under the sandbox —
  `systemctl --user status agent-tracker.service` showing `status=0/SUCCESS`, and
  `journalctl --user -u agent-tracker.service` free of `Read-only file system`,
  `Permission denied`, or OOM-kill lines. This is the point of the task: F5's restrictions
  have never once been exercised.
- **B5** — If the sandbox does block something, fix `systemd/agent-tracker.service` in the repo
  with the narrowest possible relaxation (e.g. an added `ReadWritePaths=`), reinstall, and
  re-verify. Do not disable `ProtectHome` or `ProtectSystem` wholesale.
- **B6** — Record the outcome in `docs/validation-2026-08-13.md`, following the shape of
  `docs/validation-2026-07-26.md`: rows ingested by the catch-up, wall clock, peak RSS if
  observable, the timer's first fire, and any unit change made. The interesting result is the
  one that disagrees with F6.

## 4. Decisions

- This is task 01 because every later task in this plan is validated against the store's real
  contents. Harness windows spanning a two-week hole, or a dashboard rendered from data that
  stops on 2026-07-29, would both look correct and be wrong.
- Backfill before enabling the timer, not after: a cold start inside a 240 s slot can be
  killed mid-run by the next fire's `flock --nonblock`.

## 5. Verify commands

```bash
cd ~/Projects/local-agent-tracker
.venv/bin/tracker collect --max-seconds 0 --progress   # B1; expect messages+ > 0
.venv/bin/tracker status                                # B2; latest message within hours
.venv/bin/tracker doctor                                # B2; must exit 0
systemctl --user list-timers agent-tracker.timer        # B3; must show a NEXT time
systemctl --user status agent-tracker.service           # B4; expect status=0/SUCCESS
journalctl --user -u agent-tracker.service --since today --no-pager
```

## 6. Acceptance criteria

- [ ] **A1** — `tracker status` shows `latest message` after 2026-08-12.
- [ ] **A2** — `tracker doctor` exits 0 with every check passing.
- [ ] **A3** — `systemctl --user list-timers agent-tracker.timer` shows an active timer with a
      NEXT fire time.
- [ ] **A4** — At least one timer-fired run completed with `status=0/SUCCESS` and no
      permission or OOM lines in its journal.
- [ ] **A5** — `docs/validation-2026-08-13.md` exists and records the catch-up numbers plus
      any unit change.
- [ ] **A6** — `pytest -q` still passes (nothing in the repo should have needed to change; if
      the unit file did, the suite must still be green).

## 7. Out of scope / constraints

- **No feature work.** No harness windows, no dashboard, no shipper. If ingest turns out to be
  broken against the last two weeks of transcripts, report it — fixing a parser is a separate
  task, not a silent expansion of this one.
- **Do not delete or rebuild the store.** The 26,663 existing rows are the baseline everything
  else in this plan is validated against; ingest is incremental and idempotent by design.
- **Do not weaken the sandbox** beyond the narrowest fix that makes a real failure pass (B5).
- Postgres credentials and the `EnvironmentFile=` line in the unit stay untouched — the
  shipper is out of scope for this whole increment.
