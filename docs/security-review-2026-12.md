# Security review of the website, December 2026

A review of `ecc-challenges.com` done together with the retirement of
worker protocol 1 (see [the worker API](worker-api.md)). It covers the
FastAPI service in `src/ecc_challenges/`, its templates and static assets,
the worker installers, the container images and the CloudFormation stacks in
`infra/`. The method was a manual read of every request path (authentication,
session, OAuth, forms, JSON API, presigned uploads, static files, error
handling) against the OWASP ASVS level 2 controls, checked with the existing
test suite plus the tests added in this pass. The live site could not be
probed from the review environment; everything below is from the code and
infrastructure definitions at the reviewed commit.

## Changes made in this pass

- **Protocol 1 ingest removed.** `POST /v1/register`, `POST
  /v1/runs/{id}/dps`, the checkpoint routes and `GET /v1/config` answer 410;
  the binary upload path (up to 1 MiB of untrusted bytes per request, 128 MiB
  checkpoints) and its header-driven registration are gone from the attack
  surface. The archive of earlier uploads stays read-only.
- **Hardening headers added** on every response: `Permissions-Policy`
  (camera, microphone, geolocation, payment, usb all denied),
  `Cross-Origin-Opener-Policy: same-origin` and
  `Cross-Origin-Resource-Policy: same-origin`, alongside the existing nonce
  CSP, `X-Frame-Options: DENY`, `nosniff`, `Referrer-Policy: no-referrer`
  and HSTS. A test asserts all of them on pages and error responses.
- **Heartbeat content type.** A non-JSON health report is now refused with
  415 instead of 413, so a client sees the real cause.
- **Worker refuses retired state.** A state directory holding protocol 1
  files is never reused: the worker exits `state_unusable` and keeps the
  directory as a record.

- **Key scopes added** (finding 1 below, fixed after the review). Every key
  in `ecc_public.api_keys` carries a `scope`, `worker` or `account`
  (`sql/013_api_key_scope.sql`). `POST /v1/account/keys` and
  `POST /v1/account/keys/{id}/revoke` answer 403 to a `worker` key; the
  dashboard form and `ecc keys create --scope` choose the scope, and both
  issue `worker` keys by default. Keys that existed before the migration are
  `account` keys, so no deployed worker or terminal lost a right at deploy
  time; owners should re-issue worker keys as `worker` over time. Tests cover
  the 403 for a worker key, success for an account key and the pre-migration
  default.

## Verified as sound

| Area | What was checked |
| --- | --- |
| Sessions | `ecc_session` is signed, `https_only`, `SameSite=Lax`, 24 h; the session is cleared and re-created at login (`request.session.clear()` before storing identity) so a pre-login session cannot be fixated. |
| CSRF | Every state-changing form carries a per-session token compared with `hmac.compare_digest`; the JSON account API is bearer-only and ignores cookies, so it is not reachable from a browser form. |
| OAuth | Fixed `redirect_uri` built from the configured public origin; the `campaign` passthrough is validated against the catalog, so no open redirect; the GitHub profile is read server-side. |
| API keys | `ecc1_<id>_<secret>`; only an HMAC-peppered digest is stored; lookup by id then constant-time compare; revocation is checked on every call; keys are rate limited with a token bucket and a daily byte budget per key and per account. |
| SQL | Every query is parameterised. The only string formatting in SQL concatenates fixed literals (`FOR UPDATE` suffixes, `IS NULL` filters) chosen by the server. |
| Templates | Jinja2 autoescape is on; the two `Markup` uses call `.format`, which escapes arguments; documentation is rendered by markdown-it with `html=False`. |
| Static files | `/assets/{name}` serves from a fixed allow-list of files; path traversal attempts return 404 (tested). |
| Uploads (protocol 2) | Bytes never pass through the service: the presigned PUT is bound to `Content-Length`, a SHA-256 checksum and `If-None-Match: *`, and commit re-checks the object with `head_object` before admitting it. Every record is verified by an independent pipeline before indexing; a failing batch suspends the run. |
| Body limits | JSON bodies are capped before parsing; oversize bodies get 413. |
| Errors | API errors are `{"error": ...}` with `Cache-Control: no-store`; stack traces are never returned; secrets are not logged. |
| Edge | ALB with a TLS 1.3 policy and `drop_invalid_header_fields`; HTTP redirects to HTTPS; WAFv2 rate rules (10 000 requests / 5 min per IP site-wide, 300 / 5 min on `/auth/` and `/keys`). |
| Storage | The bucket blocks public access, is versioned and encrypted, and its policy refuses non-TLS requests and any overwrite or delete of protocol 2 objects. |
| Service image | Non-root user, hash-pinned dependencies, no build tools in the final stage. |
| Installers | Download the repository at a pinned commit hash over TLS from GitHub (`ECC_REF` overrides it), build locally, write the key under `umask 077`, never echo it. |

## Findings not changed in this pass

1. **Worker keys can manage keys (medium, design). Fixed since the review,
   see "Changes made" above.** A bearer key was also accepted by `POST
   /v1/account/keys` and `POST /v1/account/keys/{id}/revoke`, which the CLI
   relies on. A key stolen from a worker host therefore let the thief mint a
   replacement key before the user noticed, or revoke the user's other keys.
   The fix is the recommended one: a scope on each key (`worker` or
   `account`), set at creation on the dashboard or with `ecc keys create
   --scope`, and the CLI needs an account-scoped key for those two commands.
   Remaining exposure: keys issued before the scope existed are `account`
   keys until their owner re-issues them.
2. **Proxy trust (low).** The service runs with
   `--forwarded-allow-ips "*"`. It is reachable only through the ALB, whose
   security group is the sole ingress, and the service never uses the client
   IP for a decision (rate limits are per key, the WAF is per IP at the
   edge), so the exposure is cosmetic. Pin the VPC CIDR if the client IP is
   ever logged or used.
3. **Inline styles in CSP (low).** `style-src 'unsafe-inline'` remains
   because Google Tag Manager's preview mode and a few templates inject
   style attributes. Scripts are nonce-only, so this does not allow script
   execution; moving the inline styles to the stylesheet would let the
   directive tighten.
4. **No `TrustedHostMiddleware` (informational).** Redirects and OAuth use
   the configured origin, not the `Host` header, and the ALB only forwards
   the site's hostnames, so Host-header injection has no sink today. Adding
   the middleware would make that property local to the application.
5. **Installer source integrity (low).** The installers trust GitHub's TLS
   for the pinned-commit tarball and do not compare a checksum. A commit
   hash pins the content, but a checksum of the archive in the script would
   also catch a compromised download path; `install.sh` and `install.ps1`
   are served by the site, so the hash would be updated with the pin.
6. **Legacy archive pipeline (housekeeping).** The audit, index and
   continuation code for the retired protocol 1 archive still runs and is
   reachable only by operators. It is correct to keep until the archive is
   either fully indexed or exported; then it can be decommissioned with its
   tables.

## Deployment note

Protocol 2 must be enabled on the deployed stack (`MulticurveEnabled=true`,
`scripts/deploy_service.py --enable-multicurve`). With it off, the
retirement of protocol 1 leaves no public upload route at all; the
dashboard then shows every campaign as "Not accepting work yet".
