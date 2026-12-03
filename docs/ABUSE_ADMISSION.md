# Admission and spending alerts — 11 October candidate

The owner and Business peers now use independent durable provider/count/work
pools. A peer exhausting the aggregate Business pool cannot consume `/ask` or
owner mini-app allowances. Existing peer, global, repeated-request and media
limits remain; the cost reservation of $0.20 for each video remains enforced.
At most 30 previously unadmitted peers can enter a paid/work pool in a rolling
24-hour window. Already active peers retain their individual limits. Counters
store hashes and metadata, not message contents.

No new hard monetary cutoff has been enabled. The owner's R8 decision requires
an approved value first. The provisional $1/day Business alert is informational
in owner settings and never blocks a reply. It uses explicitly Business-scoped
new call metrics; owner media is not inferred to be Business spending. Historical
unscoped calls, unknown token usage, unpriced models and actual provider billing
are limitations shown separately. Rates are the application's recorded estimates
dated 2026-10-07, not a verified current bill.

A read-only inspection of the requested 14-day window found only five days with
records. The separate private review report contains the aggregate observation;
it does not support a complete 14-day forecast or a guaranteed monthly bill.
Changing an alert to an automatic monetary stop needs explicit owner approval.
