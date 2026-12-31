"""The gateway must survive its database going away: fast, honest, still useful.

Observed on 2026-12-23 against the live site: `/robots.txt` and `/v1/campaigns`
answered in 0.2 s while `/health` answered 500 after 30.3 s and every
database-backed page returned nothing at all, because the pool waited its full
default on a host it could not reach. The web tier was healthy throughout.
These tests pin the three properties that outage was missing: waits are
bounded, a failure is reported as a dependency outage, and the last reading
the site did get keeps being served and is labelled as stored, not live.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import socket
import time
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest
from psycopg_pool import PoolTimeout

from ecc_challenges.app import create_app
from ecc_challenges.cache import LastGood, Unavailable
from ecc_challenges.db import Database
from ecc_challenges.leaderboard import LeaderboardReader
from ecc_challenges.status import StatusReader
from test_catalog import FakeDB, application
from test_results import UnavailableDB


class FlakyDB(FakeDB):
    """A database that answers until `fail` is set, then refuses connections."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail = False
        self.connections = 0

    @contextmanager
    def connection(self, timeout=None):
        if self.fail:
            raise RuntimeError("database is offline")
        self.connections += 1
        with super().connection() as conn:
            yield conn


def closed_port() -> int:
    """A port on loopback with nothing behind it."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_pool_bounds_the_connect_attempt_and_the_wait_for_a_connection():
    pool = Database("postgresql://user@192.0.2.1/db").pool
    assert pool.timeout == 5.0, "a caller must not wait the pool's 30 s default"
    assert pool.kwargs["connect_timeout"] == 3, "libpq must give up on an unreachable host"
    # An operator who spells the timeout out in the DSN keeps it.
    assert "connect_timeout" not in Database(
        "postgresql://user@192.0.2.1/db?connect_timeout=12").pool.kwargs


def test_open_leaves_a_usable_pool_when_the_database_is_unreachable():
    """A database that is down must not stop the web tier from booting.

    `pool.wait()` closes the pool when the first connection does not arrive,
    which would leave a task that can never recover; the probe in `open` must
    leave it open and reconnecting instead.
    """
    db = Database(f"postgresql://postgres@127.0.0.1:{closed_port()}/postgres",
                  max_size=1, open_timeout_s=1.0)
    started = time.monotonic()
    db.open()
    elapsed = time.monotonic() - started
    try:
        assert elapsed < 10, f"startup probe took {elapsed:.1f}s"
        assert not db.pool.closed, "the pool must stay open and keep reconnecting"
    finally:
        db.close()


def test_health_reports_a_database_outage_as_503():
    with TestClient(application(db=UnavailableDB()), base_url="https://ecc-challenges.com") as client:
        started = time.monotonic()
        response = client.get("/health")
    assert response.status_code == 503, "a task that cannot reach the database is unhealthy, not broken"
    assert response.json() == {"ok": False, "detail": "database is unavailable"}
    assert response.headers["retry-after"] == "15"
    assert response.headers["cache-control"] == "no-store"
    assert time.monotonic() - started < 10


def test_status_keeps_serving_the_last_reading_once_the_database_fails():
    db = FlakyDB()
    reader = StatusReader(db, ttl_seconds=0)
    live = reader.read()
    assert live["stale"] is False and live["stale_seconds"] == 0

    db.fail = True
    stored = reader.read()
    assert stored["stale"] is True, "the last good snapshot must still be served"
    assert stored["as_of"] == live["as_of"], "a stored reading keeps the time it was read"
    assert stored["campaigns"] == live["campaigns"]
    assert stored["total_archived_points"] == live["total_archived_points"]


def test_a_failing_read_is_attempted_once_per_window_not_once_per_request():
    """Each attempt costs a pool slot and a request thread; an outage must not
    multiply those by the site's traffic."""
    calls = {"n": 0}

    def load():
        calls["n"] += 1
        raise RuntimeError("database is offline")

    cache = LastGood(0, retry_seconds=60, name="test")
    cache._value, cache._read_at = {"figure": 1}, time.monotonic()
    for _ in range(25):
        assert cache.read(load)["stale"] is True
    assert calls["n"] == 1, f"{calls['n']} attempts for 25 requests"


def test_nothing_stored_leaves_the_pages_their_catalog_and_the_api_a_503():
    with pytest.raises(Unavailable):
        StatusReader(UnavailableDB(), ttl_seconds=0).read()
    with TestClient(application(db=UnavailableDB()), base_url="https://ecc-challenges.com") as client:
        page = client.get("/status")
        api = client.get("/v1/status")
    assert page.status_code == 200
    assert "Live counts are unavailable right now" in page.text
    assert "ECC2K-130" in page.text, "the published challenge list does not need the database"
    assert api.status_code == 503
    assert api.json() == {"error": "status snapshot is temporarily unavailable"}


def test_a_stale_snapshot_is_labelled_as_stored_on_the_page_and_in_the_api():
    db = FlakyDB()
    app = application(db=db)
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        assert client.get("/status").status_code == 200
        db.fail = True
        app.state.status_reader.invalidate()

        page = client.get("/status")
        api = client.get("/v1/status")
    assert page.status_code == 200
    assert "stored figures from" in page.text
    assert "last stored reading" in page.text
    assert "338,034,801" in page.text, "the combined stored figure is still shown"

    assert api.status_code == 200
    body = api.json()
    assert body["stale"] is True and body["stale_seconds"] >= 0
    assert api.headers["cache-control"] == "public, max-age=10"


def test_invalidate_forces_a_refresh_without_discarding_the_last_good_value():
    cache = LastGood(300, name="test")
    assert cache.read(lambda: {"figure": 1})["figure"] == 1
    cache.invalidate()
    assert cache.read(lambda: {"figure": 2}) == {"figure": 2, "stale": False, "stale_seconds": 0}

    cache.invalidate()

    def offline():
        raise RuntimeError("database is offline")

    served = cache.read(offline)
    assert served["figure"] == 2 and served["stale"] is True


class Breakable:
    """A real database that can be made to refuse connections mid-test."""

    def __init__(self, db):
        self.db = db
        self.fail = False

    @contextmanager
    def connection(self, timeout=None):
        if self.fail:
            raise RuntimeError("database is offline")
        with self.db.connection() as conn:
            yield conn


def test_a_stale_leaderboard_says_so_rather_than_passing_as_current(database, aws_resources, settings):
    """Standings that quietly stop counting recent work are worse than none."""
    db = Breakable(database)
    reader = LeaderboardReader(db, ttl_seconds=0)
    assert reader.read()["stale"] is False

    db.fail = True
    stored = reader.read()
    assert stored["stale"] is True and stored["entries"] == []

    app = create_app(settings, db=db, storage=aws_resources[0])
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        db.fail = False
        assert client.get("/leaderboard").status_code == 200
        db.fail = True
        app.state.leaderboard_reader.invalidate()
        page = client.get("/leaderboard")
    assert page.status_code == 200
    assert "a stored reading, not live" in page.text


# --- writer paths -----------------------------------------------------------
#
# A worker uploading points, a heartbeat and the queue workers all reach the
# same pool. Bounding their waits is only half the job: an outage must also
# reach the client as a dependency fault it should retry, and must not cost a
# queue worker its backlog or its process.


class OfflinePool:
    """A database whose pool gives up the way psycopg_pool does."""

    @contextmanager
    def connection(self, timeout=None):
        raise PoolTimeout("couldn't get a connection after 5.00 sec")
        yield  # pragma: no cover


def test_a_heartbeat_gets_503_with_retry_after_rather_than_500(aws_resources, settings):
    """A 500 says the server is broken; the server is fine and its database is not."""
    app = create_app(settings, db=OfflinePool(), storage=aws_resources[0])
    key = "ecc1_" + "a" * 24 + "_" + "b" * 43
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        response = client.post("/v1/heartbeat", headers={"Authorization": f"Bearer {key}"})
    assert response.status_code == 503
    assert response.json() == {"error": "the database is unavailable; retry shortly"}
    assert response.headers["retry-after"] == "15"
    assert response.headers["cache-control"] == "no-store"


def test_an_outage_does_not_spend_the_whole_queue(settings, aws_resources, monkeypatch):
    """Every message taken while the database is away is invisible for hours.

    The consume loop must pause on that failure instead of pulling the next
    message, which it would also fail and also push past its visibility
    timeout.
    """
    from ecc_challenges import queues

    storage, sqs, audit_url, _, _ = aws_resources
    sqs.send_message(QueueUrl=audit_url, MessageBody=json.dumps({"batch_id": 7}))

    slept = []
    monkeypatch.setattr(queues.time, "sleep", lambda seconds: slept.append(seconds))

    worker = queues.QueueWorker(OfflinePool(), storage, settings, sqs)
    taken = []

    def audit_one(item_id):
        taken.append(item_id)
        if len(taken) > 1:                      # the pause is what we are testing
            raise AssertionError("took a second message during the outage")
        with worker.db.connection():            # fails the way the real path does
            pass

    monkeypatch.setattr(worker, "audit_one", audit_one)

    receives = {"n": 0}
    real_receive = sqs.receive_message

    def receive_message(**kwargs):
        receives["n"] += 1
        if receives["n"] > 2:
            raise KeyboardInterrupt("stop the loop")
        return real_receive(**kwargs)

    monkeypatch.setattr(sqs, "receive_message", receive_message)

    with pytest.raises(KeyboardInterrupt):
        worker.poll("audit")

    assert taken == [7], "the message was attempted"
    assert queues.UNAVAILABLE_PAUSE_SECONDS in slept, f"no pause after the outage: {slept}"
    # The message was not acknowledged, so the work returns when the queue
    # makes it visible again; nothing is lost to the outage.
    in_flight = sqs.get_queue_attributes(
        QueueUrl=audit_url, AttributeNames=["ApproximateNumberOfMessagesNotVisible"])
    assert in_flight["Attributes"]["ApproximateNumberOfMessagesNotVisible"] == "1"


def test_reconcile_pauses_instead_of_exiting_when_the_database_is_away():
    """Exiting restarts the process into the same outage and loses the backoff."""
    from ecc_challenges import queues

    class Offline:
        multicurve = None

        def repair_outbox(self):
            raise PoolTimeout("couldn't get a connection after 30.00 sec")

    state = {"merge_at": 0.0}
    assert queues.reconcile_pass(Offline(), None, settings_stub(), state) == 0

    class Working:
        multicurve = None

        def repair_outbox(self):
            return 3

    assert queues.reconcile_pass(Working(), None, settings_stub(), state) == 3


def settings_stub():
    return SimpleNamespace(point_index_merge_seconds=3600)
