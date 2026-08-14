# Unpriced rows are triaged by model-id shape

An unpriced row (`cost_source = 'unknown'`, `cost_usd IS NULL`) has two causes that ADR-0004 does not distinguish, and they demand opposite responses. When the model id is a real, newly released identifier absent from the active pricing snapshot, the rate table is stale — expected by design, and the fix is `tracker pricing update`. When the model id is `NULL`, empty, or `<missing>`, no id was extracted from the transcript at all: the parser failed against a format it has not seen, and that is a bug in ingest, not in pricing. The two are separated by the shape of `messages.model` on unpriced rows, and only the second blocks a collection run from being accepted.

## Considered Options

- Hard gate on any increase in unpriced rows: rejected — it forces a pricing refresh into every catch-up, and a model released days ago may have no published rate yet, which blocks with no path forward.
- Record the count and never block: rejected — it files a broken parser and a stale price list under the same benign heading, discarding the strongest available signal that ingest regressed against unseen transcripts.

## Consequences

- `doctor` is unaffected and stays structural: its pricing check asserts `unknown ⇒ NULL cost`, which both causes satisfy. Triage is a reporting-time judgement, not an invariant.
- Every catch-up over a gap must enumerate `SELECT model, COUNT(*) FROM messages WHERE cost_source = 'unknown' GROUP BY model`, not just count rows — a bare count cannot be triaged.
- A low unpriced baseline is what makes this legible. At 2026-08-13 the store carried 1 unpriced row in 26,663, so any jump is signal rather than noise.
