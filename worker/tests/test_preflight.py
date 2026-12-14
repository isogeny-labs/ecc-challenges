"""Every enrollment failure exits with its own documented code.

A contributor's container dies before its first walk step for one of a few
reasons, and an operator reads the exit status long before the log. These
tests pin each status to the failure that produces it, and prove the preflight
takes nothing: no registration, no worker state, no engine.
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

import client as entry
import preflight

ROOT = Path(__file__).resolve().parents[2]
GOOD_KEY = "ecc1_" + "a" * 24 + "_" + "b" * 43
CONFIG_V1 = {"campaign": "ecc2k-130", "walk_id": "certicom-ecc2k130-frobenius-v1",
             "record_bytes": 32, "dp_weight": 32, "recommended_dp_weight": 34,
             "supported_dp_weights": [30, 32, 34]}


class Gateway:
    """A local stand-in that records what the preflight actually asked for."""

    def __init__(self, routes):
        self.routes = routes
        self.seen: list[tuple[str, str]] = []
        handler = _handler_for(self)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    scheme = "http"
    host = "127.0.0.1"

    @property
    def origin(self) -> str:
        return f"{self.scheme}://{self.host}:{self.server.server_port}"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


def _handler_for(gateway):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _dispatch(self):
            route = self.path.split("?")[0]
            gateway.seen.append((self.command, self.path))
            reply = gateway.routes.get(route, (404, {"error": "not found"}))
            status, body = reply
            if status in (301, 302, 307, 308):
                self.send_response(status)
                self.send_header("Location", body)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = _dispatch
        do_POST = _dispatch

        def log_message(self, *_):
            pass

    return Handler


def healthy_routes(**overrides):
    routes = {"/health": (200, {"ok": True}),
              "/v1/account": (200, {"account": {}, "keys": [], "runs": []}),
              "/v1/config": (200, CONFIG_V1)}
    routes.update(overrides)
    return routes


@pytest.fixture
def worker_env(monkeypatch, tmp_path):
    """A protocol 1 worker with a valid key and a private state directory."""
    for name in ("ECC_CAMPAIGN", "ECC_WALK", "ECC_DP_WEIGHT", "ECC_ACTION",
                 "ECC_LANES", "ECC_STEPS_PER_ROUND", "ECC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    key_file = tmp_path / "key"
    key_file.write_text(GOOD_KEY)
    state = tmp_path / "state"
    monkeypatch.setenv("ECC_PROTOCOL", "1")
    monkeypatch.setenv("ECC_API_KEY_FILE", str(key_file))
    monkeypatch.setenv("ECC_STATE_DIR", str(state))
    return state


def run(state=None):
    """The exit code the entry point would return, without raising."""
    return preflight.main()


def test_every_documented_code_is_distinct_and_named():
    codes = [value for name, value in vars(preflight).items() if name.startswith("EXIT_")]
    assert len(codes) == len(set(codes))
    assert set(codes) <= set(preflight.CODE_NAMES)
    # POSIX truncates an exit status to its low eight bits.
    assert all(0 <= code < 256 for code in codes)


def test_a_healthy_worker_passes_and_takes_nothing(worker_env, monkeypatch, capsys):
    with Gateway(healthy_routes()) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_OK
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] and report["registered"] is False
        assert report["selected"]["campaign"] == "ecc2k-130"
        assert report["protocol"] == 1
        assert all(method == "GET" for method, _ in gateway.seen)
    assert not (worker_env / "state.json").exists()
    assert not (worker_env / "registration.json").exists()
    assert not (worker_env / ".preflight-write-check").exists()


def test_missing_key_exits_key_missing(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_API_KEY_FILE", str(worker_env.parent / "absent"))
    with Gateway(healthy_routes()) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_KEY_MISSING


def test_malformed_key_exits_key_malformed(worker_env, monkeypatch, tmp_path):
    bad = tmp_path / "bad-key"
    bad.write_text("not-an-ecc-key")
    monkeypatch.setenv("ECC_API_KEY_FILE", str(bad))
    with Gateway(healthy_routes()) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_KEY_MALFORMED


def test_key_from_both_sources_exits_key_malformed(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_API_KEY", GOOD_KEY)
    with Gateway(healthy_routes()) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_KEY_MALFORMED


def test_unset_gateway_url_exits_url_invalid(worker_env, monkeypatch):
    monkeypatch.delenv("ECC_API_URL", raising=False)
    assert run() == preflight.EXIT_URL_INVALID


def test_plaintext_remote_gateway_exits_url_invalid(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_API_URL", "http://gateway.invalid")
    assert run() == preflight.EXIT_URL_INVALID


def test_redirecting_origin_exits_url_invalid(worker_env, monkeypatch):
    with Gateway(healthy_routes(**{"/health": (302, "http://127.0.0.1:1/elsewhere")})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_URL_INVALID


def test_closed_port_exits_unreachable(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_API_URL", "http://127.0.0.1:1")
    assert run() == preflight.EXIT_UNREACHABLE


def test_server_error_exits_gateway_error(worker_env, monkeypatch):
    with Gateway(healthy_routes(**{"/health": (503, {"error": "down"})})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_GATEWAY_ERROR


def test_unhealthy_body_exits_gateway_error(worker_env, monkeypatch):
    with Gateway(healthy_routes(**{"/health": (200, {"ok": False})})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_GATEWAY_ERROR


def test_rate_limited_account_exits_rate_limited(worker_env, monkeypatch):
    with Gateway(healthy_routes(**{"/v1/account": (429, {"error": "slow down"})})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_RATE_LIMITED


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_key_exits_key_rejected(worker_env, monkeypatch, status):
    with Gateway(healthy_routes(**{"/v1/account": (status, {"error": "no"})})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_KEY_REJECTED


def test_account_endpoint_absent_still_checks_the_campaign(worker_env, monkeypatch, capsys):
    """An older gateway has no account API; the key stays unproven, not refused."""
    with Gateway(healthy_routes(**{"/v1/account": (404, {"error": "gone"})})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_OK
        assert json.loads(capsys.readouterr().out)["account"]["checked"] is False


def test_unserved_campaign_exits_campaign_unknown(worker_env, monkeypatch):
    with Gateway(healthy_routes(**{"/v1/config": (404, {"error": "unknown"})})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_CAMPAIGN_UNKNOWN


def test_different_walk_exits_campaign_incompatible(worker_env, monkeypatch):
    stale = dict(CONFIG_V1, walk_id="certicom-ecc2k130-frobenius-v2")
    with Gateway(healthy_routes(**{"/v1/config": (200, stale)})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_CAMPAIGN_INCOMPATIBLE


def test_unsupported_threshold_exits_campaign_incompatible(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_DP_WEIGHT", "30")
    narrowed = dict(CONFIG_V1, supported_dp_weights=[32, 34])
    with Gateway(healthy_routes(**{"/v1/config": (200, narrowed)})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_CAMPAIGN_INCOMPATIBLE


def test_invalid_protocol_exits_usage(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_PROTOCOL", "3")
    assert run() == preflight.EXIT_USAGE


def test_protocol_1_with_another_campaign_exits_usage(worker_env, monkeypatch):
    monkeypatch.setenv("ECC_CAMPAIGN", "eccp-131")
    assert run() == preflight.EXIT_USAGE


def test_unusable_state_directory_exits_state_unusable(worker_env, monkeypatch, tmp_path):
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    monkeypatch.setenv("ECC_STATE_DIR", str(blocked))
    assert run() == preflight.EXIT_STATE_UNUSABLE


def test_saved_threshold_conflict_exits_state_unusable(worker_env, monkeypatch):
    worker_env.mkdir(parents=True)
    (worker_env / "state.json").write_text(json.dumps(
        {"protocol": "ecc-challenges-v1", "campaign": "ecc2k-130", "run_id": 7,
         "dp_weight": 34, "remote_cursor": 0, "uploaded_local": 0}))
    monkeypatch.setenv("ECC_DP_WEIGHT", "32")
    with Gateway(healthy_routes()) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_STATE_UNUSABLE


# --- protocol 2, the path a fresh container takes -------------------------


@pytest.fixture(scope="session")
def tls_certificate(tmp_path_factory):
    """A throwaway certificate for localhost: protocol 2 refuses plain HTTP."""
    pytest.importorskip("cryptography", reason="TLS gateway tests need cryptography")
    import datetime
    import ipaddress

    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name).public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName(
            [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256()))
    folder = tmp_path_factory.mktemp("tls")
    certificate_path, key_path = folder / "cert.pem", folder / "key.pem"
    certificate_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return certificate_path, key_path


@pytest.fixture
def tls_gateway(tls_certificate, monkeypatch):
    """Serve the routes over HTTPS and trust that certificate for this test."""
    import ssl
    from urllib.request import HTTPSHandler, build_opener

    certificate_path, key_path = tls_certificate

    def serve(routes):
        gateway = Gateway(routes)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate_path, key_path)
        gateway.server.socket = context.wrap_socket(gateway.server.socket, server_side=True)
        gateway.scheme = "https"
        gateway.host = "localhost"
        trust = ssl.create_default_context(cafile=str(certificate_path))
        monkeypatch.setattr(preflight, "OPENER",
                            build_opener(preflight._NoRedirect, HTTPSHandler(context=trust)))
        return gateway

    return serve


@pytest.fixture
def generic_env(worker_env, monkeypatch):
    monkeypatch.delenv("ECC_PROTOCOL", raising=False)
    return worker_env


def namespace_for(campaign):
    from ecc_challenges.multicurve.codec import namespace

    return namespace(campaign)


def generic_routes(campaign, **overrides):
    routes = healthy_routes()
    routes.pop("/v1/config")
    routes["/v2/config"] = (200, namespace_for(campaign).public())
    routes.update(overrides)
    return routes


def test_a_fresh_container_reports_the_campaign_it_would_actually_run(generic_env, tls_gateway, monkeypatch, capsys):
    """With no ECC_CAMPAIGN a new state directory does not start ECC2K-130."""
    with tls_gateway(generic_routes(entry.NEW_RUN_CAMPAIGN)) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_OK
        report = json.loads(capsys.readouterr().out)
    assert report["protocol"] == 2
    assert report["selected"]["campaign"] == entry.NEW_RUN_CAMPAIGN == "eccp-131"


def test_requesting_ecc2k_130_selects_it_on_protocol_2(generic_env, tls_gateway, monkeypatch, capsys):
    monkeypatch.setenv("ECC_CAMPAIGN", "ecc2k-130")
    with tls_gateway(generic_routes("ecc2k-130")) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_OK
        report = json.loads(capsys.readouterr().out)
    assert report["selected"]["campaign"] == "ecc2k-130"
    assert report["registered"] is False


def test_generic_namespace_mismatch_exits_campaign_incompatible(generic_env, tls_gateway, monkeypatch):
    stale = dict(namespace_for(entry.NEW_RUN_CAMPAIGN).public(), namespace_id="0" * 64)
    with tls_gateway(generic_routes(entry.NEW_RUN_CAMPAIGN, **{"/v2/config": (200, stale)})) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_CAMPAIGN_INCOMPATIBLE


def test_unknown_generic_campaign_exits_campaign_unknown(generic_env, tls_gateway, monkeypatch):
    monkeypatch.setenv("ECC_CAMPAIGN", "eccp-999")
    with tls_gateway(healthy_routes()) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_CAMPAIGN_UNKNOWN


def test_closed_saved_run_exits_state_unusable(generic_env, tls_gateway, monkeypatch):
    # A directory holding generic state keeps resuming the original campaign.
    campaign = "ecc2k-130"
    generic_env.mkdir(parents=True)
    (generic_env / "generic-state.json").write_text(json.dumps(
        {"protocol": 2, "namespace_id": namespace_for(campaign).id, "run_id": "42",
         "cursor": 0, "pending": "", "lanes": 64, "next_trail": 64, "round_steps": 256,
         "states": ""}))
    routes = generic_routes(campaign, **{"/v2/runs/42": (200, {"closed_at": "2026-12-01T00:00:00Z"})})
    with tls_gateway(routes) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_STATE_UNUSABLE


def test_mixed_protocol_state_directory_exits_state_unusable(generic_env, tls_gateway, monkeypatch):
    generic_env.mkdir(parents=True)
    (generic_env / "state.json").write_text("{}")
    (generic_env / "generic-state.json").write_text("{}")
    monkeypatch.setenv("ECC_PROTOCOL", "2")
    with tls_gateway(generic_routes("ecc2k-130")) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        monkeypatch.setenv("ECC_CAMPAIGN", "ecc2k-130")
        assert run() == preflight.EXIT_STATE_UNUSABLE


@pytest.mark.parametrize("name, value", [("ECC_LANES", "0"), ("ECC_LANES", "99999"),
                                         ("ECC_STEPS_PER_ROUND", "x"), ("ECC_ACTION", "delete"),
                                         ("ECC_WALK", "sideways")])
def test_invalid_generic_configuration_exits_usage(generic_env, tls_gateway, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with tls_gateway(generic_routes(entry.NEW_RUN_CAMPAIGN)) as gateway:
        monkeypatch.setenv("ECC_API_URL", gateway.origin)
        assert run() == preflight.EXIT_USAGE


# --- the ordinary startup path reports the same codes ---------------------


@pytest.mark.parametrize("exc, expected", [
    (preflight.KeyUnavailable("x", preflight.EXIT_KEY_MISSING), preflight.EXIT_KEY_MISSING),
    (preflight.ConfigurationError("x"), preflight.EXIT_USAGE),
    (ConnectionRefusedError("x"), preflight.EXIT_UNREACHABLE),
    (TimeoutError("x"), preflight.EXIT_UNREACHABLE),
    (RuntimeError("something else"), preflight.EXIT_INTERNAL),
])
def test_classify_maps_startup_failures(exc, expected):
    assert preflight.classify(exc) == expected


@pytest.mark.parametrize("status, expected", [
    (401, preflight.EXIT_KEY_REJECTED), (403, preflight.EXIT_KEY_REJECTED),
    (429, preflight.EXIT_RATE_LIMITED), (500, preflight.EXIT_GATEWAY_ERROR)])
def test_classify_maps_gateway_status(status, expected):
    from urllib.error import HTTPError

    assert preflight.classify(HTTPError("u", status, "m", {}, None)) == expected


def test_preflight_errors_keep_their_builtin_type():
    """Existing handlers catch ValueError and RuntimeError as they always did."""
    assert isinstance(preflight.ConfigurationError("x"), ValueError)
    assert isinstance(preflight.KeyUnavailable("x"), ValueError)
    assert isinstance(preflight.TransportError("x"), RuntimeError)
    assert isinstance(preflight.StateUnusable("x"), RuntimeError)


def subprocess_env(tmp_path, **overrides):
    env = dict(os.environ)
    env.pop("ECC_API_KEY", None)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT / "src"), env.get("PYTHONPATH"))))
    env.update(ECC_STATE_DIR=str(tmp_path / "state"),
               ECC_API_KEY_FILE=str(tmp_path / "absent-key"))
    env.update(overrides)
    return env


def test_entry_point_exits_with_the_preflight_code(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "worker/client.py"), "--preflight"],
        env=subprocess_env(tmp_path), capture_output=True, text=True, timeout=120)
    assert result.returncode == preflight.EXIT_KEY_MISSING
    assert json.loads(result.stdout)["status"] == "key_missing"
    assert "key_missing" in result.stderr
    assert not (tmp_path / "state" / "state.json").exists()


def test_ordinary_start_exits_with_the_same_code_as_preflight(tmp_path):
    """A container that dies enrolling is classified without reading its log."""
    result = subprocess.run(
        [sys.executable, str(ROOT / "worker/client.py")],
        env=subprocess_env(tmp_path), capture_output=True, text=True, timeout=120)
    assert result.returncode == preflight.EXIT_KEY_MISSING
    assert "status=key_missing" in result.stderr


def test_unknown_argument_exits_usage(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "worker/client.py"), "--wat"],
        env=subprocess_env(tmp_path), capture_output=True, text=True, timeout=120)
    assert result.returncode == preflight.EXIT_USAGE
