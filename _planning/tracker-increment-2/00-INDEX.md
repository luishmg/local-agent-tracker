# Harness attribution + local dashboard (increment 2) — Task Plan

**Task source:** grill-to-tasks interview (2026-08-13)
**Status:** Plan approved

## Approach

Increment 1 landed ingest → SQLite → terminal reports and stopped. Increment 2 adds the two
things `architecture.md` describes but the code does not do: **harness attribution** (§6) and
the **static local dashboard** (§4.4). The Postgres shipper (§4.3) stays a documented seam in
`tracker/ship.py` — the dashboard needs no homelab, so it is the cheaper path to a usable view.

Attribution is stored as a separate `harness_windows` table joined to `messages` by timestamp
range, never as columns on `messages` ([ADR-0002](../../docs/tracker-increment-2/0002-harness-windows-table-not-message-columns.md)) — this schema has no `ALTER` migration path
and git history is mutable, so a ~113-row rebuildable table is the right shape. Windows come
from `git log --first-parent` committer dates, with a sticky dirty flag
([ADR-0003](../../docs/tracker-increment-2/0003-first-parent-committer-date-and-sticky-dirty.md)).
Crucially, fingerprints **annotate** spend rather than partition it: 113 commits over 7 weeks
produce windows far too small and uneven to A/B, so Experiments remain the comparison unit
([ADR-0001](../../docs/tracker-increment-2/0001-fingerprints-annotate-experiments-compare.md)).

## Constraints

- **`messages` is never migrated.** `SCHEMA_VERSION = 1` and `migrate()` is `CREATE TABLE IF
  NOT EXISTS` only. New tables are free; new columns on `messages` are not.
- **The collector runs under a sandbox.** `ProtectHome=read-only`, `ReadWritePaths=%h/.local/share/local-agent-tracker`,
  `MemoryMax=512M`. Any git call must not write to the repos it reads.
- **Never fabricate.** Unattributable rows get an explicit state, never a guessed commit —
  same rule ADR-0004 applies to unknown pricing.
- **Message content is never stored or shipped** (`architecture.md` §8), enforced by
  `tests/test_no_raw_field_names_leak.py` and `tests/test_fixtures_are_synthetic.py`. Nothing
  in this increment reads message text.
- **Idempotency.** Re-running `tracker collect` over seen data is a no-op; that property must
  survive every change here.
- The dashboard is **self-contained**: inline CSS/JS/data, no CDN, no server, no runtime
  network access.

## Tasks

| NN | title | goal (one sentence) | size | depends on | status |
|----|-------|---------------------|------|------------|--------|
| 01 | Operationalize collection | Install the systemd timer, close the 14-day collection gap, and prove the sandbox actually works. | small | 06 | **Unblocked — resume at A5** |
| 02 | Harness window derivation + storage | Derive Harness Windows from the config repos' git history into a new `harness_windows` table on every Collector Run. | substantial | — | Todo |
| 03 | Surface harness attribution | Add `tracker report --by-harness`, a doctor invariant, and correct `architecture.md` §6. | small | 02 | Todo |
| 04 | Dashboard renderer + SVG primitives | Render a self-contained `dashboard.html` with the two cost views, from pre-aggregated data. | substantial | — | Todo |
| 05 | Remaining dashboard views | Add the experiment-comparison view with harness annotations, plus cache-hit and reliability views. | small | 03, 04 | Todo |
| 06 | Fix rollup recompute scope | Recompute Session rollups for the Sessions a Collector Run actually ingested, not those with recent transcript timestamps. | substantial | — | **Done 2026-08-13** |
| 07 | Rollup scope misses tool-only runs | Recompute a Session's Rollup when a run ingests only `tool_calls` rows for it, so `tool_call_count` cannot go stale. | small | 06 | Todo |
| 08 | Ban `Z`-spelled `ingested_at` fixtures | Add a `tests/_codescan.py` rule; `ingested_at` is TEXT-compared, so `Z` and `+00:00` sort oppositely for the same instant. | small | 06 | Todo |

02 and 04 are unblocked. 01 is unblocked and resumes at its A5.

## Resolved 2026-08-13: task 06 is done, 01 and 04 are unblocked

Running task 01 uncovered a **pre-existing latent bug**, not a regression: rollup
recompute selects Sessions by *transcript timestamp* (`now − 2 days`,
`tracker/derive/rollups.py:102-110` + `tracker/cli.py:203-206`) instead of by what the
Collector Run ingested. The 2-day constant is a proxy that only holds while the timer
runs continuously; the 15-day Watermark gap broke it. Code unchanged since `251b099`
(2026-07-27) — the path had simply never been exercised.

Effect on the live store at the time: `sessions` held **421 rows against 458** distinct
message-grain Sessions. 4 rollups were stale ($419.69) and **37 Sessions had no rollup
row at all** ($1,211.33) — a **$1,631.03** gap. `tracker doctor` saw only the 4, because
its check drove `FROM sessions s JOIN messages m` and an inner join cannot see a row
that was never inserted.

**Fixed and remediated the same day** ([ADR-0007](../../docs/adr/0007-rollup-recompute-scope-keys-on-ingest-provenance.md)).
Recompute scope now keys on `messages.ingested_at >= <run start>`; the doctor check
drives from the Message grain so a missing rollup row counts as a violation (it went
from reporting 4 violations to 41 on the same store); one `tracker collect
--full-rebuild` repaired every row in **456 ms**, reading 17 of 1,009 files. Suite is
292 passed / 3 skipped; doctor is 7/7. Full record: `06-context-done-2026-08-13.md`.

- **01 is unblocked.** Its B3 gate (`tracker doctor` exits 0) is now satisfied. Resume at
  **A5** — arm the timer, observe one real fire (A6), write `docs/validation-2026-08-13.md`
  (A8). Restore its contract from `01-context-blocked-2026-08-13.md` to the repo root
  first. Two of its claims are known false and should be corrected on resume: **B3**'s
  inference that a doctor failure means ingest regressed (this one was a latent bug, code
  untouched since 2026-07-27), and **§7**'s ban on `--full-rebuild`, which does not touch
  the store — it is derive-only.
- **04 is unblocked.** The Session grain now agrees with the Message grain, so the
  dashboard will render real numbers. It depends only on `report.py`'s `q_*` functions.
