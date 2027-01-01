"""Direct-ingest points show up in the status rate even with zero site batches."""
from __future__ import annotations

from ecc_challenges.status import StatusReader
from ecc_challenges.work import Walk, progress


def test_rate_only_walk_contributes_pace_not_work():
    expected = 60.0
    walk = Walk(32, 0, 2400, -28.41, expected, "sigma")
    result = progress([walk], expected, 24)
    assert result["points_per_hour"] == 100.0
    assert result["estimated_work_log2"] == 0.0 or result["estimated_work_log2"] is None or \
        result["estimated_work_log2"] < -99


class _Row(dict):
    pass


class _FakeConn:
    """Answers status._load's queries with canned rows, records direct-rate SQL."""

    def __init__(self):
        self.seen = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def transaction(self):
        return self

    def execute(self, sql, params=None):
        self.seen.append(sql)
        if "historical_import_parts" in sql and "loaded_at" in sql:
            return _Result([_Row(recent=4321)])
        if "historical_import_totals" in sql:
            return _Result([_Row(points=1000, last_loaded_at=None)])
        if "FROM ecc_public.runs" in sql and "dp_weight" in sql:
            return _Result([])
        if "FROM ecc_public.runs" in sql:
            return _Result([_Row(total=0, recent=0, bytes=0)])
        if "pressure_shards" in sql:
            return _Result([_Row(pending_batches=0, pending_bytes=0)])
        if "audit_state" in sql:
            return _Result([_Row(sampled_batches=0, unsampled_batches=0, failed_batches=0,
                                 unverified_batches=0, indexed_batches=0,
                                 oldest_pending_at=None, last_checked_at=None)])
        return _Result([])


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class _FakeDB:
    def __init__(self, conn):
        self._conn = conn

    def connection(self):
        return self._conn


def test_load_adds_direct_ingest_rate_to_legacy_campaign():
    conn = _FakeConn()
    snapshot = StatusReader(_FakeDB(conn))._load()
    [legacy] = [c for c in snapshot["campaigns"] if c["id"] == "ecc2k-130"]
    assert legacy["points_per_hour"] == round(4321 / snapshot["rate_window_hours"], 1)
    assert any("historical_import_parts" in sql and "loaded_at" in sql for sql in conn.seen)
