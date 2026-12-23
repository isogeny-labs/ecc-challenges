from __future__ import annotations

import uuid

from fastapi.testclient import TestClient

from ecc_challenges.app import create_app
from ecc_challenges.service import Service
from legacy_archive import LegacyArchive


def account_client(database, storage, settings):
    service = Service(database, storage, settings)
    service.upsert_account(31, "cli-person")
    # The terminal manages keys, so the key the CLI signs in with is account-scoped.
    secret = service.create_key(31, "laptop", "account")
    return service, secret, TestClient(create_app(settings, db=database, storage=storage))


def age_keys(database, account_id):
    with database.connection() as conn:
        conn.execute("UPDATE ecc_public.api_keys SET created_at=now()-interval '2 minutes' "
                     "WHERE account_id=%s", (account_id,))


def test_account_endpoints_require_a_key(database, aws_resources, settings):
    client = TestClient(create_app(settings, db=database, storage=aws_resources[0]))
    assert client.get("/v1/account").status_code == 401
    assert client.get("/v1/account/runs").status_code == 401
    assert client.post("/v1/account/leaderboard", json={"visible": True}).status_code == 401
    assert client.get("/v1/account",
                      headers={"Authorization": "Bearer ecc1_bogus"}).status_code == 401


def test_account_summary_keys_leaderboard_and_runs(database, aws_resources, settings):
    service, secret, client = account_client(database, aws_resources[0], settings)
    headers = {"Authorization": f"Bearer {secret}"}

    body = client.get("/v1/account", headers=headers).json()
    assert body["account"]["login"] == "cli-person"
    assert body["account"]["leaderboard_visible"] is False
    assert [key["label"] for key in body["keys"]] == ["laptop"]
    assert body["keys"][0]["scope"] == "account"
    assert body["runs"]["total_runs"] == 0

    key = service.authenticate(secret)
    run_id = LegacyArchive(service).register(key, str(uuid.uuid4()))["run_id"]
    runs = client.get("/v1/account/runs", headers=headers).json()
    assert runs["total_runs"] == 1 and runs["runs"][0]["id"] == str(run_id)
    assert runs["runs"][0]["campaign"] == "ecc2k-130"

    detail = client.get(f"/v1/account/runs/v1/{run_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["verification_state"] == "No submissions yet"

    # Another account's run is not visible.
    service.upsert_account(32, "someone-else")
    other = service.create_key(32, "other")
    denied = client.get(f"/v1/account/runs/v1/{run_id}",
                        headers={"Authorization": f"Bearer {other}"})
    assert denied.status_code == 404

    age_keys(database, 31)
    created = client.post("/v1/account/keys", headers=headers, json={"label": "second"})
    assert created.status_code == 201 and created.json()["key"].startswith("ecc1_")
    assert created.json()["scope"] == "worker"  # the default for a new key
    assert client.post("/v1/account/keys", headers=headers,
                       json={"label": "too-soon"}).status_code == 429
    assert client.post("/v1/account/keys", headers=headers,
                       json={"label": 3}).status_code == 400

    listed = client.post("/v1/account/leaderboard", headers=headers, json={"visible": True})
    assert listed.json() == {"leaderboard_visible": True}
    assert service.leaderboard_visible(31) is True
    assert client.post("/v1/account/leaderboard", headers=headers,
                       json={"visible": "yes"}).status_code == 400

    keys = client.get("/v1/account/keys", headers=headers).json()["keys"]
    assert {key["label"] for key in keys} == {"laptop", "second"}
    first = next(key for key in keys if key["label"] == "laptop")
    revoked = client.post(f"/v1/account/keys/{first['id']}/revoke", headers=headers,
                          content=b"")
    assert revoked.status_code == 200 and revoked.json()["revoked"] == first["id"]
    with database.connection() as conn:
        suspended = conn.execute("SELECT suspended_at FROM ecc_public.runs WHERE run_id=%s",
                                 (run_id,)).fetchone()["suspended_at"]
    assert suspended is not None


def test_worker_scoped_key_cannot_create_or_revoke_keys(database, aws_resources, settings):
    service, account_secret, client = account_client(database, aws_resources[0], settings)
    age_keys(database, 31)
    worker_secret = service.create_key(31, "rig")  # default scope: worker
    assert service.authenticate(worker_secret)["scope"] == "worker"
    assert service.authenticate(account_secret)["scope"] == "account"
    worker = {"Authorization": f"Bearer {worker_secret}"}
    account = {"Authorization": f"Bearer {account_secret}"}
    age_keys(database, 31)

    # A worker key reads the account and lists keys, including scopes.
    listed = client.get("/v1/account/keys", headers=worker)
    assert listed.status_code == 200
    assert {key["label"]: key["scope"] for key in listed.json()["keys"]} == {
        "laptop": "account", "rig": "worker"}
    assert client.get("/v1/account", headers=worker).status_code == 200

    # ... but it cannot mint a replacement or revoke the account's other keys.
    denied = client.post("/v1/account/keys", headers=worker, json={"label": "stolen"})
    assert denied.status_code == 403
    assert "account-scoped" in denied.json()["error"]
    account_key_id = next(key["id"] for key in listed.json()["keys"] if key["label"] == "laptop")
    denied = client.post(f"/v1/account/keys/{account_key_id}/revoke", headers=worker, content=b"")
    assert denied.status_code == 403
    assert service.authenticate(account_secret)["id"] == account_key_id  # still valid
    assert all(key["revoked_at"] is None for key in
               client.get("/v1/account/keys", headers=worker).json()["keys"])

    # An account key succeeds, and chooses the scope of the key it creates.
    created = client.post("/v1/account/keys", headers=account,
                          json={"label": "terminal", "scope": "account"})
    assert created.status_code == 201 and created.json()["scope"] == "account"
    assert service.authenticate(created.json()["key"])["scope"] == "account"
    assert client.post("/v1/account/keys", headers=account,
                       json={"label": "bad", "scope": "root"}).status_code == 400
    worker_key_id = next(key["id"] for key in listed.json()["keys"] if key["label"] == "rig")
    revoked = client.post(f"/v1/account/keys/{worker_key_id}/revoke", headers=account, content=b"")
    assert revoked.status_code == 200 and revoked.json()["revoked"] == worker_key_id
    assert client.get("/v1/account", headers=worker).status_code == 401


def test_keys_issued_before_the_scope_column_keep_managing_keys(database, aws_resources, settings):
    """A row inserted without a scope, as every key before migration 013 was,
    reads as ``account`` so deploying the migration locks nobody out."""
    from ecc_challenges.security import generate_key

    service, _, client = account_client(database, aws_resources[0], settings)
    key_id, secret, digest = generate_key(settings.key_pepper)
    with database.connection() as conn:
        conn.execute("INSERT INTO ecc_public.api_keys(id,account_id,label,digest) VALUES (%s,%s,%s,%s)",
                     (key_id, 31, "pre-scope", digest))
    assert service.authenticate(secret)["scope"] == "account"
    age_keys(database, 31)
    created = client.post("/v1/account/keys", headers={"Authorization": f"Bearer {secret}"},
                          json={"label": "after-upgrade"})
    assert created.status_code == 201
