# Tools

## Progress metrics (daily lab report)

`progress_metrics.py` exports this repository's progress metrics as JSONL for
the lab-wide daily report. It reads the committed challenge-instance registry
at `origin/main` (override with `--ref` or `PM_REF`) and prints one sample per
line: `metric, value, date, problem, unit, better, kind, label, source`.

- If a PR adds or changes a benchmark, leaderboard, result file or ledger
  source with a number worth tracking day over day, extend the exporter in the
  same PR. Keep metric ids stable; a renamed id is a new series.
- Never emit estimates. Omit expected rho work, operation counts and rates
  derived from distinguished points (DPs), and projected completion times. If a
  source is missing, emit nothing for it; a missing walk rate is not a measured
  zero. Omit non-finite values. Iteration totals counted from worker
  checkpoints stay in, because they do not depend on DP density.
- Live gateway counts and local ingest snapshots are separate from committed
  repository data. Snapshot samples identify the source filename and SHA-256.
  An invalid Git reference is an error.
- `python3 tools/progress_metrics.py --since 2026-10-01` must finish in under a
  minute, use only the standard library, run no builds and never read
  repository data from the working tree. The optional public gateway request
  has a 25-second total deadline, and an unavailable gateway does not block
  local exports.

## Attack audit (`/algorithms`)

`attack_audit.py` decides, from the pinned domain parameters of all 24
challenges, which non-generic attack each curve admits: anomalous (#E = q, a
total break), supersingular, a small embedding degree (MOV / Frey-Rück), and a
proper subfield to run Weil descent in. `--write` stores the result in
`src/ecc_challenges/attack_audit.json`, which the frontier table on
`/algorithms` renders; `tests/test_attack_audit.py` recomputes it from the
parameters at a cheap bound on every test run, so the stored file cannot drift.

Searching the embedding degree to the default 2^20 takes a few seconds, which
is why the page reads a stored result rather than computing one per request.
The page may not claim a curve is out of reach of an attack that this script
does not check.

## Cost landscape figure (`/algorithms`)

`algorithm_figures.py` prints the numbers behind the cost-versus-size chart,
and with `--svg` the chart itself, for pasting into
`src/ecc_challenges/templates/algorithms.html`. It plots exhaustive search, the
square-root search Certicom's own estimates assume, and the leading term of
each subexponential bound claimed in December 2026 — with the hidden constants
dropped, which is why those lines are dashed and labelled as not a cost.
Re-run it if the catalogue changes, and paste the new `<svg>` over the old one.
