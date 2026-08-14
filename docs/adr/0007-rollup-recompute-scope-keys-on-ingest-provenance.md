# Rollup recompute scope keys on ingest provenance, not transcript time

Session Rollups are recomputed rather than incremented, but the recompute selected which
Sessions to touch by *transcript timestamp* — a hardcoded `now − 2 days` — which is only a
proxy for "what this Collector Run just ingested". The proxy holds while the timer fires every
five minutes and fails the moment ingest is not steady-state: a 15-day Watermark gap closed on
2026-08-13 appended 15,080 Messages whose timestamps predated the window, leaving 4 Rollups
stale and 37 Sessions with no Rollup row at all — $1,631.03 unattributed in a store whose
Message grain was entirely correct. We now select by ingest provenance instead:
`messages.ingested_at >= <the run's start>`.

## Considered Options

Threading the touched `(agent, session_id)` set from `RunStats` through to `rebuild_sessions`
was the alternative. It is more explicit and needs no index, but it couples `derive` to ingest
internals and loses correctness if a run dies between writing Messages and recomputing. The
predicate is data-driven, so it recovers on the next run either way. `ingested_at` is a
trustworthy first-ingest marker precisely because `upsert_messages` is `ON CONFLICT DO NOTHING`
(ADR-0005): re-ingesting a Message never rewrites it.

## Consequences

Rollup correctness no longer depends on how recently an Agent wrote a Message, only on when
this system first stored it — so backfills, resumed Sessions and newly discovered old
transcripts are all handled by construction rather than by a window wide enough to cover them.

The `doctor` Rollup check must drive from the Message grain, not `FROM sessions`. An inner join
starting at `sessions` cannot see a Session that was never inserted, which is why the check
reported 4 violations while the store held 41. A missing Rollup row is a violation of this
invariant, not an absence of evidence.

Keying scope on *Message* provenance leaves one gap, accepted knowingly. A Claude Code `user`
line yields `tool_calls` rows but no `messages` row, so a Collector Run that ingests only
appended tool-result lines for a Session updates `tool_calls` without recomputing that Session's
Rollup — leaving `tool_call_count` and `tool_error_count` stale. The old wall-clock window
masked this, because such a Session was almost always inside it. `doctor` cannot see it either:
the check compares `cost_usd` only. The fix is cheap when wanted — `OR` a second `EXISTS` over
`tool_calls.ingested_at` into the scope predicate — but it needs its own index and coverage.
