"""Prove a worker can enroll before it spends GPU time, and name what stopped it.

`client.py --preflight` runs every startup check a worker makes before its
first walk step: the API key, the gateway origin, reachability, authentication,
the selected campaign's compatibility with this image, and the state
directory. It registers no run, writes no worker state and starts no engine.

It exits 0 when the worker would enroll, and otherwise with a code naming the
failing class, so an operator can classify a dead container from its exit
status alone instead of reading its log:

    0   the worker would enroll
    10  operator configuration is invalid (ECC_PROTOCOL, ECC_ACTION, lanes)
    11  no API key: neither ECC_API_KEY nor the key file could be read
    12  the API key is malformed, or supplied by both file and environment
    13  ECC_API_URL is missing, not a usable HTTPS origin, or redirects away
    20  the gateway is unreachable (DNS, TCP, TLS or timeout)
    21  the gateway answered with a server error
    22  the gateway rate-limited this worker
    30  the gateway rejected the API key (unknown, revoked or disabled)
    40  the gateway does not serve the selected campaign
    41  the campaign's walk or record format differs from this image
    50  the state directory is unusable, locked, or belongs to another run
    1   an unexpected error; the message on stderr names it

Codes group by tens: 1x local configuration, 2x transport, 3x authentication,
4x campaign, 5x local state. `classify` maps the same failures raised on the
ordinary startup path, so a worker that dies enrolling exits with the code its
preflight would have returned.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import socket
import ssl
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

EXIT_OK = 0
EXIT_INTERNAL = 1
EXIT_USAGE = 10
EXIT_KEY_MISSING = 11
EXIT_KEY_MALFORMED = 12
EXIT_URL_INVALID = 13
EXIT_UNREACHABLE = 20
EXIT_GATEWAY_ERROR = 21
EXIT_RATE_LIMITED = 22
EXIT_KEY_REJECTED = 30
EXIT_CAMPAIGN_UNKNOWN = 40
EXIT_CAMPAIGN_INCOMPATIBLE = 41
EXIT_STATE_UNUSABLE = 50

CODE_NAMES = {
    EXIT_OK: "ok",
    EXIT_INTERNAL: "internal_error",
    EXIT_USAGE: "configuration_invalid",
    EXIT_KEY_MISSING: "key_missing",
    EXIT_KEY_MALFORMED: "key_malformed",
    EXIT_URL_INVALID: "gateway_url_invalid",
    EXIT_UNREACHABLE: "gateway_unreachable",
    EXIT_GATEWAY_ERROR: "gateway_error",
    EXIT_RATE_LIMITED: "rate_limited",
    EXIT_KEY_REJECTED: "key_rejected",
    EXIT_CAMPAIGN_UNKNOWN: "campaign_unknown",
    EXIT_CAMPAIGN_INCOMPATIBLE: "campaign_incompatible",
    EXIT_STATE_UNUSABLE: "state_unusable",
}

DEFAULT_ORIGIN = "https://ecc-challenges.com"
BODY_LIMIT = 1 << 20


class PreflightError(Exception):
    """A startup failure an operator can act on, carrying its exit code."""

    code = EXIT_INTERNAL

    def __init__(self, message: str, code: int | None = None, *, remedy: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code
        self.remedy = remedy


# These keep the exception types the worker already raises, so existing
# `except ValueError` and `except RuntimeError` handlers behave unchanged.
class ConfigurationError(PreflightError, ValueError):
    code = EXIT_USAGE


class KeyUnavailable(PreflightError, ValueError):
    code = EXIT_KEY_MISSING


class OriginInvalid(PreflightError, ValueError):
    code = EXIT_URL_INVALID


class TransportError(PreflightError, RuntimeError):
    code = EXIT_UNREACHABLE


class GatewayRefused(PreflightError, RuntimeError):
    code = EXIT_GATEWAY_ERROR


class CampaignMismatch(PreflightError, RuntimeError):
    code = EXIT_CAMPAIGN_INCOMPATIBLE


class StateUnusable(PreflightError, RuntimeError):
    code = EXIT_STATE_UNUSABLE


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A redirect means the configured origin is not the gateway: a proxy,
        # a captive portal or a scheme the operator did not intend. Never
        # follow it; the Authorization header would travel with it.
        raise OriginInvalid(
            f"gateway redirected ({code}); ECC_API_URL does not address the gateway",
            EXIT_URL_INVALID)


OPENER = build_opener(_NoRedirect)


def status_to_code(status: int) -> int:
    """The exit code for a gateway HTTP status, without per-endpoint meaning."""
    if status in (401, 403):
        return EXIT_KEY_REJECTED
    if status == 429:
        return EXIT_RATE_LIMITED
    return EXIT_GATEWAY_ERROR


def classify(exc: BaseException) -> int:
    """The exit code for a failure raised anywhere on the startup path."""
    if isinstance(exc, PreflightError):
        return exc.code
    if isinstance(exc, HTTPError):  # a subclass of URLError; check it first
        return status_to_code(exc.code)
    if isinstance(exc, (URLError, ssl.SSLError, socket.gaierror, ConnectionError, TimeoutError)):
        return EXIT_UNREACHABLE
    return EXIT_INTERNAL


def _reason(exc: URLError) -> str:
    reason = getattr(exc, "reason", exc)
    return getattr(reason, "strerror", None) or str(reason) or type(exc).__name__


def fetch(origin: str, path: str, key: str | None = None, *, timeout: int = 30):
    """GET a gateway path. Raises HTTPError so the caller can read the status."""
    headers = {"User-Agent": "ecc-challenges-preflight/1"}
    if key is not None:
        headers["Authorization"] = "Bearer " + key
    request = Request(origin.rstrip("/") + path, headers=headers, method="GET")
    try:
        with OPENER.open(request, timeout=timeout) as response:
            body = response.read(BODY_LIMIT)
    except HTTPError:
        raise
    except OriginInvalid:
        raise
    except URLError as exc:
        # Never include the request headers; they carry the key.
        raise TransportError(f"cannot reach the gateway: {_reason(exc)}",
                             EXIT_UNREACHABLE) from None
    except (TimeoutError, ssl.SSLError, ConnectionError) as exc:
        raise TransportError(f"cannot reach the gateway: {exc}", EXIT_UNREACHABLE) from None
    try:
        return json.loads(body)
    except ValueError:
        raise GatewayRefused(f"gateway answered {path} with a non-JSON body",
                             EXIT_GATEWAY_ERROR) from None


def load_key() -> str:
    """The contributor key. read_api_key raises KeyUnavailable with its code."""
    import client as sigma

    return sigma.read_api_key()


def resolve_origin(protocol: int) -> str:
    """The gateway origin the chosen protocol would use."""
    origin = os.environ.get("ECC_API_URL")
    if protocol == 1:
        # Protocol 1 reads ECC_API_URL directly and has no default.
        if not origin:
            raise OriginInvalid("ECC_API_URL is not set", EXIT_URL_INVALID,
                                remedy=f"set ECC_API_URL={DEFAULT_ORIGIN}")
        return origin
    return origin or DEFAULT_ORIGIN


def validate_origin(protocol: int, origin: str, key: str) -> None:
    """Reuse each protocol's own origin rules rather than restating them."""
    try:
        if protocol == 1:
            import client as sigma

            sigma.API(origin, key)
        else:
            from generic.client import API as GenericAPI

            GenericAPI(origin, key)
    except ValueError as exc:
        raise OriginInvalid(str(exc), EXIT_URL_INVALID) from None


def check_state(root: Path, protocol: int) -> dict:
    """Prove the state directory is usable without disturbing a saved run."""
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".preflight-write-check"
        probe.write_text("")
        probe.unlink()
    except OSError as exc:
        raise StateUnusable(f"state directory {root} is not writable: {exc.strerror}",
                            EXIT_STATE_UNUSABLE,
                            remedy="mount a writable volume at ECC_STATE_DIR") from None
    sigma_state = (root / "state.json").exists()
    generic_state = (root / "generic-state.json").exists()
    if protocol == 2 and sigma_state:
        raise StateUnusable(
            "state directory holds a protocol 1 run; select a separate volume",
            EXIT_STATE_UNUSABLE)
    if protocol == 2:
        from generic.client import lock_state_directory

        try:
            handle = lock_state_directory(root)
        except OSError:
            raise StateUnusable(
                f"another worker already holds {root}; one worker per state directory",
                EXIT_STATE_UNUSABLE) from None
        handle.close()  # closing releases the advisory lock
    return {"path": str(root), "resuming": sigma_state or generic_state}


def check_reachable(origin: str) -> None:
    try:
        health = fetch(origin, "/health", timeout=20)
    except HTTPError as exc:
        raise GatewayRefused(f"gateway health check returned HTTP {exc.code}",
                             status_to_code(exc.code)) from None
    if not isinstance(health, dict) or not health.get("ok"):
        raise GatewayRefused("gateway reported itself unhealthy", EXIT_GATEWAY_ERROR)


def check_identity(origin: str, key: str) -> dict:
    """Prove the key authenticates, using a read-only account endpoint."""
    try:
        account = fetch(origin, "/v1/account", key)
    except HTTPError as exc:
        if exc.code in (401, 403):
            raise GatewayRefused(
                "gateway rejected the API key; it is unknown, revoked or disabled",
                EXIT_KEY_REJECTED,
                remedy="create a fresh key on the dashboard") from None
        if exc.code == 404:
            # An older gateway without the account API; the key is unproven.
            return {"checked": False, "reason": "gateway has no account endpoint"}
        raise GatewayRefused(f"account check returned HTTP {exc.code}",
                             status_to_code(exc.code)) from None
    if not isinstance(account, dict):
        raise GatewayRefused("account check returned an unexpected body", EXIT_GATEWAY_ERROR)
    runs = account.get("runs") or []
    campaigns = sorted({run.get("campaign") for run in runs
                        if isinstance(run, dict) and run.get("campaign")})
    # Report shape only: never the account identity or any key material.
    return {"checked": True, "runs": len(runs), "run_campaigns": campaigns}


def _weight_for(root: Path, config: dict) -> int:
    from protocol import DP_WEIGHT, DP_WEIGHTS

    saved = None
    state_path = root / "state.json"
    if state_path.exists():
        try:
            saved = json.loads(state_path.read_text()).get("dp_weight")
        except ValueError:
            raise StateUnusable("state.json is not readable JSON", EXIT_STATE_UNUSABLE) from None
    fallback = saved if saved is not None else config.get(
        "recommended_dp_weight", config.get("dp_weight", DP_WEIGHT))
    try:
        weight = int(os.environ.get("ECC_DP_WEIGHT", str(fallback)))
    except ValueError:
        raise ConfigurationError("ECC_DP_WEIGHT must be an integer", EXIT_USAGE) from None
    if saved is not None and weight != saved:
        raise StateUnusable(
            "existing run has a different reporting threshold; use a separate state directory",
            EXIT_STATE_UNUSABLE)
    if weight not in DP_WEIGHTS or weight not in config.get(
            "supported_dp_weights", [config.get("dp_weight")]):
        raise CampaignMismatch("gateway does not support the requested sigma reporting threshold",
                               EXIT_CAMPAIGN_INCOMPATIBLE)
    return weight


def check_campaign_v1(origin: str, root: Path, campaign: str) -> dict:
    from protocol import CAMPAIGN, WALK_ID

    try:
        config = fetch(origin, f"/v1/config?campaign={quote(campaign, safe='')}")
    except HTTPError as exc:
        if exc.code in (400, 404):
            raise CampaignMismatch(f"gateway does not serve campaign {campaign}",
                                   EXIT_CAMPAIGN_UNKNOWN) from None
        raise GatewayRefused(f"campaign config returned HTTP {exc.code}",
                             status_to_code(exc.code)) from None
    if (config.get("campaign"), config.get("walk_id"), config.get("record_bytes")) != (
            CAMPAIGN, WALK_ID, 32):
        raise CampaignMismatch(
            "gateway campaign or record format is incompatible with this image",
            EXIT_CAMPAIGN_INCOMPATIBLE, remedy="pull the current worker image")
    return {"campaign": campaign, "walk_id": config.get("walk_id"),
            "dp_weight": _weight_for(root, config)}


def check_campaign_v2(origin: str, root: Path, campaign: str, key: str) -> dict:
    from ecc_challenges.multicurve.codec import canonical, namespace
    from generic.client import namespace_for_state, selected_walk

    walk = selected_walk()  # already validated by check_generic_configuration
    explicit_walk = "ECC_WALK" in os.environ
    try:
        ns = namespace(campaign) if not explicit_walk else namespace(campaign, None, walk)
    except ValueError as exc:
        raise CampaignMismatch(f"{exc}; campaign {campaign} is not one this image serves",
                               EXIT_CAMPAIGN_UNKNOWN) from None
    path = root / "generic-state.json"
    pinned, saved = False, None
    if path.exists():
        try:
            saved = json.loads(path.read_text())
        except ValueError:
            raise StateUnusable("generic-state.json is not readable JSON",
                                EXIT_STATE_UNUSABLE) from None
        saved_id = saved.get("namespace_id")
        older = (namespace_for_state(campaign, saved_id)
                 if saved_id != ns.id and not explicit_walk else None)
        if older is not None:
            ns, pinned = older, True
    report = {"campaign": ns.campaign, "namespace_id": ns.id, "walk": ns.walk["id"],
              "pinned_to_saved_walk": pinned}
    if not pinned:
        query_walk = f"&walk={walk}" if explicit_walk else ""
        try:
            remote = fetch(origin, f"/v2/config?campaign={ns.campaign}{query_walk}")
        except HTTPError as exc:
            if exc.code in (400, 404):
                raise CampaignMismatch(f"gateway does not serve campaign {ns.campaign}",
                                       EXIT_CAMPAIGN_UNKNOWN) from None
            raise GatewayRefused(f"campaign config returned HTTP {exc.code}",
                                 status_to_code(exc.code)) from None
        if canonical(remote) != canonical(ns.public()):
            raise CampaignMismatch(
                "worker and gateway namespaces differ; update the pinned image",
                EXIT_CAMPAIGN_INCOMPATIBLE, remedy="pull the current worker image")
    if saved is not None and saved.get("run_id"):
        try:
            status = fetch(origin, f"/v2/runs/{saved['run_id']}", key)
        except HTTPError as exc:
            if exc.code in (404, 410):
                raise StateUnusable(
                    "the gateway does not know this saved run; preserve the directory",
                    EXIT_STATE_UNUSABLE) from None
            raise GatewayRefused(f"saved run lookup returned HTTP {exc.code}",
                                 status_to_code(exc.code)) from None
        if status.get("closed_at"):
            raise StateUnusable(
                "run is closed; preserve this checkpoint and choose a new state directory",
                EXIT_STATE_UNUSABLE)
        report["run_id"] = saved["run_id"]
    return report


def check_generic_configuration() -> None:
    """Every generic setting startup rejects locally, before any network work."""
    from generic.client import selected_walk

    try:
        selected_walk()
    except ValueError as exc:
        raise ConfigurationError(str(exc), EXIT_USAGE) from None
    for name, limit in (("ECC_LANES", 4096), ("ECC_STEPS_PER_ROUND", 1048576)):
        value = os.environ.get(name)
        if value is None:
            continue
        try:
            number = int(value)
        except ValueError:
            raise ConfigurationError(f"{name} must be an integer", EXIT_USAGE) from None
        if not 1 <= number <= limit:
            raise ConfigurationError(f"{name} must be between 1 and {limit}", EXIT_USAGE)
    action = os.environ.get("ECC_ACTION", "work")
    if action not in ("work", "close"):
        raise ConfigurationError("ECC_ACTION must be work or close", EXIT_USAGE)


def preflight(root: Path | None = None) -> dict:
    """Run every enrollment check. Raises PreflightError; returns the report."""
    import client as sigma

    if root is None:
        root = Path(os.environ.get("ECC_STATE_DIR", "/data"))
    protocol, campaign = sigma.resolve_target(root)
    if protocol == 2:
        check_generic_configuration()
    state = check_state(root, protocol)
    key = load_key()
    origin = resolve_origin(protocol)
    validate_origin(protocol, origin, key)
    check_reachable(origin)
    identity = check_identity(origin, key)
    if protocol == 1:
        selected = check_campaign_v1(origin, root, campaign)
    else:
        selected = check_campaign_v2(origin, root, campaign, key)
    return {"ok": True, "exit_code": EXIT_OK, "status": CODE_NAMES[EXIT_OK],
            "gateway": origin, "protocol": protocol, "state": state,
            "account": identity, "selected": selected, "registered": False}


def main() -> int:
    try:
        report = preflight()
    except Exception as exc:  # reported as an exit code, never a traceback
        code = classify(exc)
        failure = {"ok": False, "exit_code": code,
                   "status": CODE_NAMES.get(code, "internal_error"),
                   "error": f"{type(exc).__name__}: {exc}"}
        remedy = getattr(exc, "remedy", None)
        if remedy:
            failure["remedy"] = remedy
        print(json.dumps(failure, sort_keys=True), flush=True)
        print(f"preflight failed: {failure['status']} (exit {code}): {exc}",
              file=sys.stderr, flush=True)
        return code
    print(json.dumps(report, sort_keys=True), flush=True)
    return EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
