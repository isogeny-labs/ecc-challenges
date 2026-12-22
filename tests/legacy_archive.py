"""Test-only seeding of the retired protocol 1 archive.

The public ingest for the original ECC2K-130 sigma worker (register, binary
batch upload, checkpoint) was retired from the service: every `/v1/runs/*`
route answers 410. The audit, index, continuation and history code still
reads `ecc_public.runs` and `ecc_public.batches`, so tests of that archive
processing seed rows the way the retired ingest wrote them. This mirrors the
removed service methods closely enough for those tests; it is not a client.
"""
from __future__ import annotations

import hashlib
from uuid import UUID

from ecc_challenges.protocol import CAMPAIGN, DP_WEIGHT, DP_WEIGHTS, RECORD_BYTES, WALK_ID, check_records
from ecc_challenges.service import Rejected, Service


class LegacyArchive:
    def __init__(self, service: Service):
        self.service = service
        self.db = service.db
        self.storage = service.storage
        self.settings = service.settings

    def _active_run(self, conn, run_id: int, key: dict, lock: bool = False) -> dict:
        suffix = " FOR UPDATE OF r" if lock else ""
        row = conn.execute("""
            SELECT r.* FROM ecc_public.runs r JOIN ecc_public.api_keys k ON k.id=r.key_id
            WHERE r.run_id=%s AND r.account_id=%s AND r.key_id=%s
              AND r.suspended_at IS NULL AND k.revoked_at IS NULL
        """ + suffix, (run_id, key["account_id"], key["id"])).fetchone()
        if not row:
            raise Rejected(401, "run or key is unavailable")
        return row

    def register(self, key: dict, registration_id: str, dp_weight: int = DP_WEIGHT) -> dict:
        assert dp_weight in DP_WEIGHTS
        nonce = UUID(registration_id)
        with self.db.connection() as conn:
            prior = conn.execute("""
                SELECT run_id,dp_weight FROM ecc_public.runs WHERE key_id=%s AND registration_id=%s
            """, (key["id"], nonce)).fetchone()
            if prior:
                return self._result(prior["run_id"], prior["dp_weight"])
            for _ in range(self.settings.run_id_end - self.settings.run_id_start + 1):
                run_id = conn.execute("SELECT nextval('ecc_public.run_id_seq') AS id").fetchone()["id"]
                if not self.settings.run_id_start <= run_id <= self.settings.run_id_end:
                    continue
                if not self.storage.reserve_run(run_id):
                    continue
                conn.execute("""
                    INSERT INTO ecc_public.runs(run_id,account_id,key_id,registration_id,dp_weight)
                    VALUES (%s,%s,%s,%s,%s)
                """, (run_id, key["account_id"], key["id"], nonce, dp_weight))
                return self._result(run_id, dp_weight)
        raise Rejected(503, "run ID range exhausted")

    @staticmethod
    def _result(run_id: int, dp_weight: int) -> dict:
        return {"run_id": run_id, "campaign": CAMPAIGN, "walk_id": WALK_ID, "dp_weight": dp_weight}

    def upload_batch(self, key: dict, run_id: int, offset: int, data: bytes) -> dict:
        if offset < 0 or offset % RECORD_BYTES:
            raise Rejected(400, "invalid byte offset")
        with self.db.connection() as conn:
            dp_weight = self._active_run(conn, run_id, key)["dp_weight"]
        try:
            count = check_records(data, run_id, dp_weight)
        except ValueError as exc:
            raise Rejected(400, str(exc)) from exc
        digest = hashlib.sha256(data).hexdigest()
        object_key = self.storage.batch_key(run_id, offset, digest)
        with self.db.connection() as conn:
            run = self._active_run(conn, run_id, key, lock=True)
            prior = conn.execute("""
                SELECT sha256,byte_length FROM ecc_public.batches WHERE run_id=%s AND byte_offset=%s
            """, (run_id, offset)).fetchone()
            if prior:
                if prior["sha256"] == digest and prior["byte_length"] == len(data):
                    return {"ok": True, "duplicate": True, "cursor": run["cursor"]}
                raise Rejected(409, "offset already holds different bytes")
            if offset != run["cursor"]:
                raise Rejected(409, "offset does not equal server cursor")
            shard = run_id % 16
            shard_limit = max(1, self.settings.max_pending_batches // 16)
            pressure = conn.execute("""
                SELECT pending_batches FROM ecc_public.pressure_shards WHERE shard=%s
            """, (shard,)).fetchone()
            if not pressure or pressure["pending_batches"] >= shard_limit:
                raise Rejected(503, "verification backlog is full; pause and retry", 60)
            self.service._charge_daily_bytes(conn, key, len(data))
            self.storage.put_immutable(object_key, data)
            conn.execute("""
                UPDATE ecc_public.pressure_shards
                SET pending_batches=pending_batches+1,pending_bytes=pending_bytes+%s WHERE shard=%s
            """, (len(data), shard))
            row = conn.execute("""
                INSERT INTO ecc_public.batches(run_id,byte_offset,byte_length,records,sha256,object_key)
                VALUES (%s,%s,%s,%s,%s,%s) RETURNING id
            """, (run_id, offset, len(data), count, digest, object_key)).fetchone()
            conn.execute("""
                UPDATE ecc_public.runs SET cursor=cursor+%s,total_bytes=total_bytes+%s,last_seen_at=now()
                WHERE run_id=%s
            """, (len(data), len(data), run_id))
            batch_id = row["id"]
        try:
            self.storage.send(self.settings.audit_queue_url, batch_id)
            with self.db.connection() as conn:
                conn.execute("UPDATE ecc_public.batches SET audit_enqueued_at=now() WHERE id=%s", (batch_id,))
        except Exception:
            pass
        return {"ok": True, "records": count, "cursor": offset + len(data)}

    def upload_checkpoint(self, key: dict, run_id: int, offset: int, data: bytes) -> dict:
        digest = hashlib.sha256(data).hexdigest()
        object_key = self.storage.checkpoint_key(run_id, digest)
        with self.db.connection() as conn:
            run = self._active_run(conn, run_id, key, lock=True)
            if offset != run["cursor"]:
                raise Rejected(409, "checkpoint offset must equal DP cursor")
            self.service._charge_daily_bytes(conn, key, len(data))
            self.storage.put_immutable(object_key, data)
            conn.execute("""
                UPDATE ecc_public.runs SET checkpoint_key=%s,checkpoint_at=%s,last_seen_at=now()
                WHERE run_id=%s
            """, (object_key, offset, run_id))
        return {"ok": True, "sha256": digest, "cursor": offset}
