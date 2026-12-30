"""Run-scoped health, protocol-correct rates and private detail pages."""
from dataclasses import replace
from html import unescape
import math
import re
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from ecc_challenges.app import create_app
from ecc_challenges.service import Service
from ecc_challenges.status import StatusReader
from ecc_challenges.work import sigma_dp_log2
from test_key_activity import another_key, session_cookie
from test_multicurve import admit, dp, platform
from legacy_archive import LegacyArchive
from test_pipeline import record


def test_each_worker_has_independent_health_and_private_details(platform, database, aws_resources, settings):
    generic, platform_key, _, ns, *_ = platform
    service = generic.legacy
    owner = platform_key["account_id"]
    secret = another_key(service, owner, "shared key")
    key = service.authenticate(secret)
    first, second = [generic.register(key, ns.campaign, str(uuid4()))["run_id"] for _ in range(2)]
    service.upsert_account(13, "outsider")
    foreign_secret = service.create_key(13, "other")
    app = create_app(replace(settings, multicurve_enabled=True), db=database, storage=aws_resources[0])
    with TestClient(app, base_url=settings.public_origin) as client:
        route = f"/dashboard/workers/v2/{first}"
        assert client.get(route).status_code == 401
        client.cookies.set("ecc_session", session_cookie(owner, settings))
        assert "Reporting unavailable" in client.get(route).text
        payload = {"protocol": "v2", "run_id": str(first), "state": "computing",
                   "version": "test", "platform": "Linux", "backend": "cuda"}
        headers = {"Authorization": "Bearer " + secret}
        assert client.post("/v1/heartbeat", headers=headers, json=payload).status_code == 204
        runs = {row["id"]: row for row in service.account_runs(owner, include_generic=True)["runs"]}
        assert runs[str(first)]["health_state"] == "Computing"
        assert runs[str(second)]["health_state"] == "Reporting unavailable"
        assert runs[str(first)]["points"] == 0 and runs[str(first)]["last_batch_at"] is None
        response = client.get(route)
        assert response.status_code == 200 and "no-store" in response.headers["cache-control"]
        assert "No batches received yet" in response.text and secret not in response.text
        for state, label in (("upload_retry", "Upload trouble"), ("backpressure", "Upload backlog")):
            assert client.post("/v1/heartbeat", headers=headers, json={**payload, "state": state}).status_code == 204
            assert label in client.get(route).text
        with database.connection() as conn:
            conn.execute("UPDATE ecc_public.dp_runs SET last_ping_at=now()-interval '181 seconds' WHERE id=%s", (first,))
        assert "Disconnected" in client.get(route).text
        assert client.post("/v1/heartbeat", headers={"Authorization": "Bearer " + foreign_secret}, json=payload).status_code == 404
        for invalid in ({**payload, "state": "invented"}, {**payload, "secret": "never store"}, [],
                        {**payload, "run_id": "not-a-uuid"}, {**payload, "version": "x" * 81},
                        {**payload, "protocol": "v3"}):
            assert client.post("/v1/heartbeat", headers=headers, json=invalid).status_code == 400
        assert client.post("/v1/heartbeat", headers=headers, json={**payload, "protocol": "v1", "run_id": "50000"}).status_code == 410
        client.cookies.set("ecc_session", session_cookie(13, settings))
        assert client.get(route).status_code == 404
        assert client.get("/dashboard/workers/v1/not-an-id").status_code == 404
        assert client.get("/dashboard/workers/v2/not-a-uuid").status_code == 404
        service.revoke_key(owner, key["id"])
        assert client.post("/v1/heartbeat", headers=headers, json=payload).status_code == 401


@pytest.mark.parametrize("weight", [30, 32, 34])
def test_sigma_rate_matches_campaign_and_excludes_rejected_batches(database, aws_resources, settings, weight):
    service = Service(database, aws_resources[0], settings)
    legacy = LegacyArchive(service)
    service.upsert_account(12, "owner")
    key = service.authenticate(service.create_key(12, "worker"))
    run = legacy.register(key, str(uuid4()), weight)["run_id"]
    legacy.upload_batch(key, run, 0, record(run, 1))
    legacy.upload_batch(key, run, 32, record(run, 2))
    with database.connection() as conn:
        conn.execute("UPDATE ecc_public.batches SET audit_state='quarantined' WHERE byte_offset=32")
    activity = service.account_runs(12)["runs"][0]
    campaign = next(r for r in StatusReader(database).read()["campaigns"] if r["id"] == "ecc2k-130")
    expected = round(math.log2(2 ** -sigma_dp_log2(weight) / 86400), 2)
    assert activity["dp_bits"] == weight
    assert activity["operations_per_second_log2"] == campaign["operations_per_second_log2"] == expected
    detail = service.worker_detail(12, "v1", str(run), include_generic=False)
    assert detail["failed"] == 1 and detail["pending"] == 1
    assert detail["verification_state"] == "Needs attention"
    checks = campaign["verification"]
    assert checks["failed_batches"] == 1 and checks["oldest_pending_at"]
    assert checks["last_checked_at"] is None and checks["sampled_batches"] == 0


def test_generic_rate_health_and_owner_lookup(platform):
    generic, key, run, ns, *_ = platform
    admit(platform, [dp(ns, trail=1)])
    service = generic.legacy
    payload = {"protocol": "v2", "run_id": str(run["run_id"]), "state": "computing"}
    service.record_heartbeat(key, payload)
    detail = service.worker_detail(key["account_id"], "v2", str(run["run_id"]), include_generic=True)
    assert detail["health_state"] == "Computing" and detail["pending"] == 1
    assert detail["operations_per_second_log2"] == round(ns.dp_bits - math.log2(86400), 2)
    assert service.account_runs(999, include_generic=True)["runs"] == []
    generic.close_run(key, run["run_id"])
    assert service.worker_detail(key["account_id"], "v2", str(run["run_id"]), include_generic=True)["health_state"] == "Closed"
    from ecc_challenges.service import Rejected
    with pytest.raises(Rejected):
        service.record_heartbeat(key, payload)


def test_terminal_audit_needs_attention_but_is_not_queued(database, aws_resources, settings):
    service = Service(database, aws_resources[0], settings)
    legacy = LegacyArchive(service)
    service.upsert_account(12, "owner")
    key = service.authenticate(service.create_key(12, "worker"))
    run = legacy.register(key, str(uuid4()))["run_id"]
    legacy.upload_batch(key, run, 0, record(run, 1))
    with database.connection() as conn:
        conn.execute("UPDATE ecc_public.batches SET audit_state='unverified',audit_finished_at=now()")
    detail = service.worker_detail(12, "v1", str(run), include_generic=False)
    assert detail["pending"] == 0 and detail["oldest_pending_at"] is None
    assert detail["unresolved"] == 1 and detail["verification_state"] == "Needs attention"
    campaign = next(r for r in StatusReader(database).read()["campaigns"] if r["id"] == "ecc2k-130")
    assert campaign["verification"]["unverified_batches"] == 1
    assert campaign["verification"]["oldest_pending_at"] is None
    with TestClient(create_app(settings, db=database, storage=aws_resources[0]),
                    base_url=settings.public_origin) as client:
        client.cookies.set("ecc_session", session_cookie(12, settings))
        page = client.get(f"/dashboard/workers/v1/{run}")
        assert page.status_code == 200
        assert "1 batch unresolved" in page.text and "not queued for automatic retry" in page.text
    # New work still contributes queue age even when an older audit timed out.
    legacy.upload_batch(key, run, 32, record(run, 2))
    detail = service.worker_detail(12, "v1", str(run), include_generic=False)
    assert detail["pending"] == 1 and detail["oldest_pending_at"] is not None
    assert detail["unresolved"] == 1


def test_issued_key_page_refreshes_selected_dashboard(database, aws_resources, settings):
    settings = replace(settings, multicurve_enabled=True)
    service = Service(database, aws_resources[0], settings)
    legacy = LegacyArchive(service)
    service.upsert_account(12, "owner")
    with TestClient(create_app(settings, db=database, storage=aws_resources[0]),
                    base_url=settings.public_origin) as client:
        client.cookies.set("ecc_session", session_cookie(12, settings))
        issued = client.post("/keys", data={"csrf": "test-csrf", "label": "launch worker",
                                           "campaign": "eccp-131"})
        assert issued.status_code == 200
        # The panel names the scope of the key it just made and carries the
        # secret in the copy-ready commands (#106 gave the heading its scope;
        # this test kept asserting the heading that commit replaced, so it had
        # been failing since, unseen without a database).
        assert "Copy your new worker key now" in issued.text
        secret = re.search(r'<div class="code secret">([^<]+)</div>', issued.text).group(1)
        assert f"ECC_API_KEY={secret} sh" in issued.text
        target = unescape(re.search(r'data-live-url="([^"]+)"', issued.text).group(1))
        refreshed = client.get(target)
        assert refreshed.status_code == 200
        assert 'value="eccp-131" selected' in refreshed.text
        # Shown once: neither the panel nor the secret survives the refresh.
        assert "Copy your new worker key now" not in refreshed.text
        assert secret not in refreshed.text
        assert len(service.account_keys(12)) == 1


def test_campaign_survives_oauth_without_open_redirect(database, aws_resources, settings, monkeypatch):
    settings = replace(settings, multicurve_enabled=True)
    app = create_app(settings, db=database, storage=aws_resources[0])
    async def token(request): return {"access_token": "test"}
    class Profile:
        def raise_for_status(self): pass
        def json(self): return {"id": 12, "login": "owner"}
    async def profile(*args, **kwargs): return Profile()
    monkeypatch.setattr(app.state.oauth.github, "authorize_access_token", token)
    monkeypatch.setattr(app.state.oauth.github, "get", profile)
    with TestClient(app, base_url=settings.public_origin) as client:
        page = client.get("/challenges/eccp-131")
        assert '/auth/github?campaign=eccp-131' in page.text
        assert client.get("/auth/github?campaign=https://evil.invalid", follow_redirects=False).status_code == 400
        assert client.get("/auth/github?campaign=eccp-131", follow_redirects=False).status_code == 302
        callback = client.get("/auth/callback", follow_redirects=False)
        assert callback.status_code == 303 and callback.headers["location"] == "/dashboard?campaign=eccp-131"
        page = client.get(callback.headers["location"])
        assert 'value="eccp-131" selected' in page.text
        assert '/assets/live.js' in page.text
        assert "script-src 'self'" in page.headers["content-security-policy"]
        asset = client.get("/assets/live.js")
        assert asset.status_code == 200 and 'text/javascript' in asset.headers['content-type']
