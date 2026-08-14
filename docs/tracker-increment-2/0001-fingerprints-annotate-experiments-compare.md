# Harness Fingerprints annotate; Experiments are the comparison unit

`architecture.md` §6 called the Harness Fingerprint the automatic answer to *"same model,
before vs after my change"*, with `GROUP BY model, fingerprint` as the query. Measurement
killed that: the three config repos hold **113 first-parent commits inside the 7-week corpus**
(pi-config 36, ai-skills 71, claude-config 6), so a fingerprint defined as the tuple of their
HEADs yields ~113 windows over 26,663 messages — ~200 messages each, wildly uneven, some
only minutes long because ai-skills takes three commits in an afternoon. A cost comparison
across those windows measures *what work happened to be done that day*, not the harness.

So a Fingerprint is **annotation**: it tells you what the harness was when an anomaly
appeared. The intentional A/B comparison stays with Experiments (`tracker experiment
start/stop`), which is the mechanism whose windows are drawn around a change on purpose and
are therefore long enough and comparable enough to carry a signal.

## Consequences

- Each message resolves to **per-repo** commit refs, not a single fingerprint id. The tuple
  is a derived view for display, never a stored grouping key — see ADR-0002 for where the
  refs live.
- `architecture.md` §6 is rewritten by the task that implements this; the paragraph claiming
  fingerprints are the comparison unit is wrong as written.
- The dashboard's comparison view is driven by Experiment windows, with harness changes drawn
  as annotation markers on the time axis rather than as the grouping dimension.
- The "zero user discipline" property §6 advertised is genuinely reduced. Getting a real
  before/after still requires declaring an Experiment. That is the honest trade: an automatic
  number that cannot support the conclusion is worse than an explicit one that can.
