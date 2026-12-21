# Worker API reference

Everything needed to contribute distinguished points from a worker you wrote
yourself: the HTTP API, both wire protocols, the upload transaction, error
semantics and a minimal example. The reference worker in this repository
(`worker/`) is itself written against this API; nothing else is required.

Base URL: `https://ecc-challenges.com`. Every endpoint below speaks JSON
except where marked binary. `GET /v1/status` and `GET /v1/campaigns` are the
machine-readable site data; the rest requires an API key.

Two protocols coexist:

| | Protocol 1 | Protocol 2 |
| --- | --- | --- |
| Prefix | `/v1/` | `/v2/` |
| Campaign | ECC2K-130 only (sigma/Frobenius walk) | all 24 Certicom challenges |
| Records | 32-byte orbit keys | fixed-width affine witnesses |
| Upload | direct binary POST | intent, S3 PUT, commit |
| Status | frozen; legacy GPU client | current contract for new workers |

New workers should use protocol 2: it is the only one extended for new curves,
and its records carry enough information for the server to check every point
individually before it enters collision search.

## Authentication

Send the API key as a bearer token on every request:

```
Authorization: Bearer ecc1_0123456789abcdef012345_abCd...43chars...
```

Keys have the form `ecc1_<24 hex key id>_<43-char urlsafe secret>` and are
shown exactly once, at creation, on the [dashboard](/dashboard) or via
`ecc-cli keys create`. A key is bound to one GitHub account; revoking it on
the dashboard takes effect immediately. Requests without a valid, unrevoked
key get `401 {"error": "invalid API key"}`.

**Rate limiting.** Each authenticated request costs one token; uploads cost
one token per 64 KiB of body (a 1 MiB batch costs 16). Each key holds at most
240 tokens and refills at 4 tokens per second. Over the limit:

```
HTTP 429  Retry-After: 15
{"error": "API key rate limit exceeded"}
```

Back off for the indicated seconds rather than retrying immediately. Upload
bytes are also charged against a daily per-key budget; see
[admission and capacity](/docs/admission-and-capacity).

## Errors

All `/v1/`, `/v2/` and `/health` errors are JSON:

```json
{"error": "message"}
```

| Code | Meaning | Correct response |
| --- | --- | --- |
| 400 | malformed body, bad offset, unsupported threshold | fix the client; retrying will not help |
| 401 | invalid/revoked key, or run not owned by this key | stop; check the key |
| 409 | state conflict (duplicate offset with different bytes, closed run, wrong walk) | reconcile against the server cursor |
| 410 | upload intent expired | request a fresh intent |
| 413 | body too large | split the batch |
| 415 | wrong `Content-Type` | set it exactly as specified below |
| 429 | rate limit | wait out `Retry-After` |
| 503 | verification backlog full, release not enabled for this key | pause; a `Retry-After` header may be present |

A failed independent check of an uploaded point does not return an error at
upload time: the point is checked asynchronously, and a batch that fails
verification suspends the run and revokes its key (see
[storage and verification](/docs/multicurve-storage)). Workers should
therefore verify their own points before uploading, as the reference worker
does.

## Public endpoints (no key)

- `GET /health` — liveness probe; `{"status": "ok"}` when healthy.
- `GET /v1/status` — the site's status snapshot: per-campaign points,
  estimated work as powers of two, runs, queue depth. Cached for about a
  minute; suitable for dashboards.
- `GET /v1/campaigns` — the pinned challenge registry: parameters, walk
  metadata, worker image names.

## Protocol 1 — ECC2K-130 sigma walk

For workers of the original Certicom Frobenius walk (the vendored
`ec2k-gpu` client). Records are 32 bytes: an 8-byte little-endian seed whose
top 16 bits encode the run ID, followed by the 24-byte x-coordinate of an
orbit key in the normal basis.

1. **Discover the walk:**

   ```
   GET /v1/config?campaign=ecc2k-130
   ```

   Returns `walk_id`, `dp_weight` (32), `supported_dp_weights` (30/32/34),
   `recommended_dp_weight` (34), `record_bytes` (32) and `max_batch_bytes`
   (1 MiB).

2. **Register a run.** Body must be empty. Headers:
   `X-Registration-Id: <UUIDv4>` (generated once per run and stored; reusing
   the same UUID with the same threshold returns the same run, which makes
   registration crash-safe), optional `X-DP-Weight` (30/32/34, default 32),
   and `X-Walk-Id: certicom-ecc2k130-frobenius-v1` (default; other values are
   refused).

   ```
   POST /v1/register
   → 201 {"run_id": 40130, "campaign": "ecc2k-130",
          "walk_id": "certicom-ecc2k130-frobenius-v1", "dp_weight": 32}
   ```

3. **Walk and upload.** Iterate the walk (see the
   [Pollard rho page](/pollard-rho) and the vendored client for the step
   function). Each distinguished point becomes one 32-byte record; batches of
   up to 32,768 records go to

   ```
   POST /v1/runs/{run_id}/dps?offset={byte_offset}
   Content-Type: application/octet-stream
   Content-Length: <exact length>

   <raw records>
   → 201 {"ok": true, "records": 512, "cursor": 476754400}
   ```

   `offset` must equal the run's current cursor exactly; the cursor advances
   by the batch length. Offsets are multiples of 32. Re-uploading the exact
   same bytes at the same offset returns `{"ok": true, "duplicate": true,
   "cursor": ...}`; different bytes at an occupied offset return 409.

   Server-side admission checks every record: the seed must belong to the
   registered run, and x must be under 2^131 with even Hamming weight at most
   `dp_weight`. Records failing these are rejected with 400 and the batch
   message.

4. **Cursor and checkpoints.**

   ```
   GET  /v1/runs/{run_id}
   → {"run_id": 40130, "cursor": 476774880, "checkpoint_at": null,
      "dp_weight": 32, "campaign": "ecc2k-130",
      "walk_id": "certicom-ecc2k130-frobenius-v1"}
   ```

   `POST /v1/runs/{run_id}/checkpoint?offset=...` stores walk state
   (application/octet-stream, up to 128 MiB, geometry validated against the
   public sigma build); `GET /v1/runs/{run_id}/checkpoint` returns it with
   the byte cursor in the `X-DP-Cursor` response header. Checkpoints let a
   worker resume after restart; the reference client fsyncs and atomically
   renames them every 60 seconds.

5. **Heartbeat (optional).** `POST /v1/heartbeat` with an empty body (or a
   small JSON health report) returns `204`. A ping never counts as point
   activity.

## Protocol 2 — all-curve workers

Protocol 2 covers every challenge. A run is pinned to one *namespace*: one
campaign, one walk version, one record width. All records in a namespace have
the same fixed width, published in the namespace manifest.

1. **Read the configuration.**

   ```
   GET /v2/config?campaign=ecc2-131
   → 200 { namespace manifest }
   ```

   The manifest contains `protocol: 2`, `campaign`, `instance_sha256` (the
   pinned curve parameters), `walk` (version 2–5), a `codec` block
   (`field_bytes`, `scalar_bytes`, `record_bytes`, coordinate order),
   `max_batch_bytes`, the walk's `dp_bits`, jump-table coefficients, and for
   negation walks the cycle-handling parameters. `GET ...?walk=certicom-affine-radding32-negmap-v4`
   selects a specific walk where more than one is offered; without `walk` the
   campaign default is used (the negation-class walk on the 131-bit curves,
   the v2 adding walk elsewhere). Pass the manifest through unchanged when
   registering — the run is bound to it by SHA-256.

2. **Register a run.**

   ```
   POST /v2/register
   Content-Type: application/json

   {"campaign": "ecc2-131", "registration_id": "<UUIDv4>", "walk": "<optional walk id>"}
   → 201 {"protocol": 2, "run_id": "<UUID>", "namespace_id": "<hex sha256>",
          "campaign": "ecc2-131", "record_bytes": 84, "cursor": 0,
          "total_records": 0, "config": { ...manifest... }, "closed_at": null}
   ```

   The body must contain exactly `campaign` and `registration_id`, optionally
   `walk`; unknown or missing fields are refused (400). As in protocol 1, the
   `registration_id` UUID makes registration idempotent per key. Keep the
   whole registration response in your state directory: it is the run's
   identity.

3. **Upload a batch — three transactions.** Witness bytes never pass through
   the control plane; they go straight to the archive object store.

   **a. Intent.**

   ```
   POST /v2/runs/{run_id}/batches
   Content-Type: application/json

   {"offset": 0, "byte_length": 680, "records": 10,
    "sha256": "<hex sha256 of the exact batch bytes>"}
   → 201 {"protocol": 2, "batch_id": "<UUID>", "upload_intent_id": "<UUID>",
          "run_id": "...", "namespace_id": "...", "offset": 0,
          "byte_length": 680, "records": 10, "sha256": "...",
          "expires_at": "<ISO 8601>", "state": "reserved",
          "upload": {"url": "https://<bucket>.s3.<region>.amazonaws.com/...",
                     "method": "PUT", "headers": {...}} }
   ```

   `offset` must be the run cursor and a multiple of `record_bytes`;
   `byte_length` ≤ 1 MiB and `records = byte_length / record_bytes`. The
   intent expires (about 15 minutes); after expiry request another one (the
   old batch id then 410s). An intent whose object already exists comes back
   with `"upload": null` and `"state": "admitted"` — go straight to commit.

   **b. Object PUT.** If `upload` is present, `PUT` the exact batch bytes to
   `upload.url` with the exact `upload.headers` (they pin the checksum and
   length). The client must accept only `https://*.amazonaws.com` URLs. An
   HTTP 412 means the immutable object already exists with identical bytes —
   that is fine, continue to commit.

   **c. Commit.**

   ```
   POST /v2/runs/{run_id}/batches/{batch_id}/commit
   → {"ok": true, "batch_id": "...", "run_id": "...", "namespace_id": "...",
      "cursor": 680, "batch_end_cursor": 680, "records": 10,
      "state": "admitted", "admission_key": "...", "duplicate": false}
   ```

   The commit response is the acknowledgement: verify `namespace_id`,
   `run_id`, `batch_id` and `batch_end_cursor == offset + byte_length`
   against your local intent before advancing your cursor, and persist the
   `admission_key` with your state. A duplicate commit of the same batch is
   answered with `"duplicate": true` and the same admission key; commit never
   loses points. If the process dies between PUT and commit, re-request the
   intent for the same offset: the byte-identical path returns the existing
   admitted batch.

4. **Record format.** Each record is `record_bytes` wide, laid out as:

   ```
   u64 little-endian  trail id        (identifies the walk lane that produced it)
   u64 little-endian  steps           (walk steps taken by that lane, cumulative)
   field_bytes big-endian  x          (the distinguished point's x-coordinate)
   field_bytes big-endian  y
   scalar_bytes big-endian  a         (R = aG + bQ coefficients, mod n)
   scalar_bytes big-endian  b
   ```

   Coordinates are in the curve's natural byte width (e.g. 24 bytes for a
   191-bit prime field), padded with leading zero bytes to `field_bytes`.
   Coefficients satisfy `R = aG + bQ` for the stored representative, with
   `(a, b)` negated mod `n` whenever the representative is the negative of
   the computed point (negation walks). The server re-checks this identity,
   on-curve membership, the trail/steps bookkeeping and the distinguished
   test for every record before indexing.

5. **Walks and distinguished points.** The manifest's `walk` field selects
   the step function:

   - `certicom-affine-radding32-v2` (walk 2): 32-way adding walk; a point is
     distinguished when the trailing `dp_bits` bits of a SHA-256 digest of
     the point are zero. Valid for every curve.
   - `...xonly-v3` (walk 3): partition and DP test read from bits of x only;
     defined for the two 131-bit curves.
   - `...negmap-v4` (walk 4): walk 3 on the classes `{P, −P}` with a
     deterministic cycle escape; the default for `ecc2-131` and `eccp-131`.
   - `certicom-affine-negation-class32-v1` (walk 5): negation-class walk
     with the parameters published in the manifest.

   `dp_bits` in the manifest is the per-curve threshold; a record is only
   accepted if its point passes that test. Use the walk implementation in
   `worker/generic/` (C++17, compiles for CPU, CUDA and Metal from the same
   source) or the Python reference in
   `src/ecc_challenges/multicurve/negation_walk.py`; both are byte-exact
   against the server's checks.

6. **Run status and closing.**

   ```
   GET  /v2/runs/{run_id}   → registration fields plus total_bytes,
                              per-state batch counts and pending_batch_id
   POST /v2/runs/{run_id}/close
   → {"run_id": "...", "namespace_id": "...", "closed_at": "<ISO 8601>"}
   ```

   Closing refuses (409) while an upload is pending; finish or let the intent
   expire first. A closed run accepts nothing further — register a new run in
   a fresh state directory to continue.

## Minimal example

A complete protocol-2 upload loop, in the style the reference worker uses
(`worker/generic/client.py`), for any campaign:

```python
import hashlib, json, urllib.request, uuid

ORIGIN = "https://ecc-challenges.com"
KEY = "ecc1_..."  # never commit this

def call(method, path, body=None, ctype="application/json"):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(ORIGIN + path, method=method, data=data, headers={
        "Authorization": "Bearer " + KEY,
        **({"Content-Type": ctype} if body is not None or method == "POST" else {})})
    with urllib.request.urlopen(req, timeout=90) as r:
        return json.load(r) if r.headers.get("content-type", "").startswith("application/json") \
            else r.read()

cfg = call("GET", "/v2/config?campaign=ecc2-131")
codec = cfg["codec"]
fb, sb = codec["field_bytes"], codec["scalar_bytes"]
assert cfg["record_bytes"] == 16 + 2 * fb + 2 * sb
reg = call("POST", "/v2/register",
           {"campaign": "ecc2-131", "registration_id": str(uuid.uuid4())})
run, ns, record_bytes = reg["run_id"], reg["namespace_id"], reg["record_bytes"]
cursor = reg["cursor"]

# ... walk, collect distinguished records (trail_id, steps, x, y, a, b) ...
records = [(0, 4096,
            (0x12).to_bytes(fb, "big"), (0x56).to_bytes(fb, "big"),
            (123).to_bytes(sb, "big"), (456).to_bytes(sb, "big"))]
batch = b"".join(t.to_bytes(8, "little") + s.to_bytes(8, "little") + x + y + a + b
                 for t, s, x, y, a, b in records)
assert len(batch) == len(records) * record_bytes

intent = call("POST", f"/v2/runs/{run}/batches", {
    "offset": cursor, "byte_length": len(batch), "records": len(records),
    "sha256": hashlib.sha256(batch).hexdigest()})
assert intent["namespace_id"] == ns and intent["offset"] == cursor
if intent["upload"] is not None:                      # PUT the object once
    req = urllib.request.Request(intent["upload"]["url"], method="PUT", data=batch,
                                 headers=intent["upload"]["headers"])
    try:
        urllib.request.urlopen(req, timeout=120)
    except urllib.error.HTTPError as e:
        assert e.code == 412                          # already stored, identical bytes
ack = call("POST", f"/v2/runs/{run}/batches/{intent['batch_id']}/commit")
assert ack["namespace_id"] == ns and ack["batch_end_cursor"] == cursor + len(batch)
cursor = ack["cursor"]                                # persist state atomically
```

Protocol 1 is simpler still — one POST per batch:

```bash
curl -sS -X POST "https://ecc-challenges.com/v1/runs/40130/dps?offset=$OFFSET" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/octet-stream" \
  --data-binary @batch.bin
```

## Operational notes for third-party workers

- **Persist state atomically.** Write your cursor, pending records and walk
  state to a temporary file, fsync, rename over the target, fsync the
  directory (the reference `atomic()` helper). A crash between commit and
  local state update is recoverable: the server tolerates exact duplicate
  uploads.
- **One worker per state directory.** The reference client holds an exclusive
  lock; two workers sharing a directory will race the cursor.
- **Verify before uploading.** Every emitted DP should be re-checked against
  the curve and the witness identity locally first; a bad batch suspends the
  run.
- **Respect 429 and 503.** Both are expected under load; the reference client
  pauses and retries with backoff instead of hammering.
- **Heartbeats are optional** but keep a run's `last_seen_at` fresh for the
  status page's activity figures.
- **Keep the walk deterministic from your persisted state.** The server
  replays sampled batches from the seed/trail information and compares
  records byte-for-byte; a walk that is not reproducible from its own state
  will fail audit.

## Stability

`/v1` is frozen: it exists for the legacy ECC2K-130 client and will not gain
fields or campaigns. `/v2` is the current contract; changes are announced in
this repository and the walk IDs are content-addressed, so a run is always
pinned to the exact walk it registered under. Questions: open an issue on
[GitHub](https://github.com/isogeny-labs/ecc-challenges) or see the
[contributing guide](/docs/contributing).