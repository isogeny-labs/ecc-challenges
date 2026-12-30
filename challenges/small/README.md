# Generated small-bit-size ECDLP challenges

Fresh challenge instances in the three Certicom families (Koblitz binary,
random binary, random prime) at bit sizes **below** the published
[ECC-Challenges](https://ecc-challenges.com/status) list (which starts at
79 bits). Intended as warm-up / calibration targets for solver pipelines:
small enough to solve in seconds-to-hours, large enough to exercise real
code paths (binary-field arithmetic, Koblitz Frobenius, prime-field rho).

## Files

- `public.json` — one record per challenge, in the same format as
  `src/ecc_challenges/multicurve/instances.json` (`Instance.public()`),
  including `instance_sha256` bindings.
- No secrets in this repository. Each `Q` is `k·G` for a planted secret
  `k ∈ [2, n-1]` held back by the generator; solve to recover it.

## Ladder

| id | family | field bits | subgroup bits | cofactor |
|----|--------|-----------|---------------|----------|
| gen-pr17-* | prime | 17 | 17 | 1 |
| gen-pr23-* | prime | 23 | 20 | 11 |
| gen-pr31-* | prime | 31 | 27 | 16 |
| gen-pr41-* | prime | 41 | 38 | 12 |
| gen-pr53-* | prime | 53 | 50 | 10 |
| gen-pr61-* | prime | 61 | 61 | 1 |
| gen-pr79-* | prime | 79 | 78 | 3 |
| gen-bi17-* | binary | 17 | 13 | 24 |
| gen-bi23-* | binary | 23 | 20 | 10 |
| gen-bi31-* | binary | 31 | 29 | 4 |
| gen-bi41-* | binary | 41 | 38 | 8 |
| gen-bi53-* | binary | 53 | 53 | 2 |
| gen-bi61-* | binary | 61 | 60 | 4 |
| gen-bi79-* | binary | 79 | ≥75 | — |
| gen-ko17-* | koblitz | 17 | 17 | 2 |
| gen-ko19-* | koblitz | 19 | 17 | 4 |
| gen-ko23-* | koblitz | 23 | 23 | 2 |
| gen-ko41-* | koblitz | 41 | 40 | 4 |
| gen-ko83-* | koblitz | 83 | 82 | 4 |
| gen-ko97-* | koblitz | 97 | 95 | 4 |

Koblitz sizes are not a smooth ladder on purpose: `#E(GF(2^m))` depends
only on `(a, m)`, not on the field representation, and many small `m`
(31, 53, 61, 79, …) have group orders whose largest prime factor is too
small to make a real challenge. `scripts/generate_small_challenges.py`
computes `#E` from the Lucas trace sequence and rejects those `(a, m)`
outright instead of retrying irreducible polynomials forever.

## Generation

```
uv run python scripts/generate_small_challenges.py \
    --kind {koblitz|binary|prime} --bits M [--count N] [--seed S] \
    --out public.json --secrets secrets.json
```

Method: random field and curve, point order by BSGS inside the Hasse
interval, self-contained Pollard-rho factoring, keep the largest prime
factor `n` with `n > max(4·√q, 2^(bits-5))` so `n` pins `#E` uniquely;
`G = (#E/n)·P`, `Q = k·G`. Every record passes `Instance.validate()`
and was checked against its planted secret before publication
(`Q == k·G`, `instance_sha256` match). Binary/Koblitz degrees must be
odd (half-trace point search). Keep `--secrets` output private; it is
the answer key.

These are toy/warm-up instances by construction — every size here is
within reach of a laptop Pollard-rho; no security claim is made or
implied.
