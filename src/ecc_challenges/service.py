"""Accounts, keys, rate limits and run history. Protocol 2 admission lives in
multicurve.service; the retired protocol 1 ingest is gone, and its archived runs
in ecc_public.runs are read here only as contribution history."""

from __future__ import annotations

import math
from datetime import datetime, timezone

from psycopg.types.json import Jsonb

from .work import sigma_dp_log2
from uuid import UUID

from .protocol import CAMPAIGN, RECORD_BYTES
from .security import KEY_SCOPES, generate_key, parse_and_digest, same_digest


class Rejected(Exception):
    def __init__(self, status: int, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class Service:
    def __init__(self, db, storage, settings):
        self.db = db
        self.storage = storage
        self.settings = settings

    def upsert_account(self, github_id: int, login: str) -> None:
        if github_id <= 0 or not login or len(login) > 80:
            raise Rejected(400, "invalid GitHub identity")
        with self.db.connection() as conn:
            conn.execute("""
                INSERT INTO ecc_public.accounts(github_id,login) VALUES (%s,%s)
                ON CONFLICT(github_id) DO UPDATE SET login=excluded.login, updated_at=now()
            """, (github_id, login))

    def leaderboard_visible(self, account_id: int) -> bool | None:
        """Whether the account is named on the leaderboard; None before migration 012."""
        with self.db.connection() as conn:
            row = conn.execute("""
                SELECT (to_jsonb(a)->>'leaderboard_visible')::boolean AS visible
                FROM ecc_public.accounts a WHERE github_id=%s
            """, (account_id,)).fetchone()
        return None if row is None else row["visible"]

    def account_identity(self, account_id: int) -> dict:
        with self.db.connection() as conn:
            row = conn.execute("""
                SELECT a.github_id, a.login, a.suspended_at,
                       (to_jsonb(a)->>'leaderboard_visible')::boolean AS leaderboard_visible
                FROM ecc_public.accounts a WHERE a.github_id=%s
            """, (account_id,)).fetchone()
        if not row:
            raise Rejected(404, "account not found")
        return {"github_id": row["github_id"], "login": row["login"],
                "suspended": row["suspended_at"] is not None,
                "leaderboard_visible": row["leaderboard_visible"]}

    def set_leaderboard_visible(self, account_id: int, visible: bool) -> None:
        if self.leaderboard_visible(account_id) is None:
            raise Rejected(503, "leaderboard settings are not available yet")
        with self.db.connection() as conn:
            conn.execute("UPDATE ecc_public.accounts SET leaderboard_visible=%s, updated_at=now() "
                         "WHERE github_id=%s", (visible, account_id))

    def account_keys(self, account_id: int) -> list[dict]:
        with self.db.connection() as conn:
            keys = conn.execute("""
                WITH run_activity AS (
                    SELECT key_id,total_bytes / 32 AS points_received
                    FROM ecc_public.runs WHERE account_id=%s
                    UNION ALL
                    SELECT key_id,total_records AS points_received
                    FROM ecc_public.dp_runs WHERE account_id=%s
                ), key_activity AS (
                    SELECT key_id,sum(points_received) AS points_received
                    FROM run_activity GROUP BY key_id
                )
                SELECT k.id,k.label,k.scope,k.created_at,k.revoked_at,k.last_used_at,
                       k.last_ping_at,coalesce(a.points_received,0) AS points_received,
                       (k.revoked_at IS NULL AND owner.suspended_at IS NULL AND
                        coalesce(k.last_ping_at > now()-interval '3 minutes',false)) AS worker_active
                FROM ecc_public.api_keys k LEFT JOIN key_activity a ON a.key_id=k.id
                JOIN ecc_public.accounts owner ON owner.github_id=k.account_id
                WHERE k.account_id=%s ORDER BY k.created_at DESC,k.id
            """, (account_id, account_id, account_id)).fetchall()
        for key in keys:
            for field in ("created_at", "last_ping_at", "last_used_at"):
                if key[field] is not None:
                    key[field] = key[field].astimezone(timezone.utc)
        return keys

    def account_runs(self, account_id: int, *, include_generic: bool = False, limit: int = 50, run_id: str | None = None, protocol: str | None = None) -> dict:
        """This account's runs with their recent submission rate, and its latest
        distinguished-point batches across both protocols."""
        with self.db.connection() as conn:
            runs = conn.execute("""
                SELECT r.run_id::text AS id,%s AS campaign,r.dp_weight AS dp_bits,k.label AS key_label,
                  'v1' AS protocol,r.last_ping_at,r.health,
                  r.created_at,r.last_seen_at,r.suspended_at,NULL::timestamptz AS closed_at,
                  r.total_bytes/%s AS points,b.last_hour,b.last_day,b.last_batch_at,
                  count(*) OVER () AS all_runs,
                  count(*) FILTER (WHERE r.suspended_at IS NULL
                    AND r.last_seen_at>=now()-interval '15 minutes') OVER () AS all_active,
                  coalesce(sum(r.total_bytes/%s) OVER (),0) AS all_points,
                  coalesce(sum(b.last_hour) OVER (),0) AS all_last_hour,
                  coalesce(sum(b.last_day) OVER (),0) AS all_last_day
                FROM ecc_public.runs r JOIN ecc_public.api_keys k ON k.id=r.key_id
                CROSS JOIN LATERAL (
                  SELECT coalesce(sum(records) FILTER (WHERE created_at>=now()-interval '1 hour'),0) AS last_hour,
                    coalesce(sum(records) FILTER (WHERE created_at>=now()-interval '24 hours'),0) AS last_day,
                    max(created_at) AS last_batch_at
                  FROM ecc_public.batches WHERE run_id=r.run_id
                    AND audit_state NOT IN ('failed','quarantined')) b
                WHERE r.account_id=%s AND (%s::text IS NULL OR r.run_id::text=%s)
                  AND (%s::text IS NULL OR %s='v1')
                ORDER BY r.last_seen_at DESC LIMIT %s
            """, (CAMPAIGN, RECORD_BYTES, RECORD_BYTES, account_id, run_id, run_id, protocol, protocol, limit)).fetchall()
            groups = [runs]
            recent = conn.execute("""
                SELECT b.created_at,b.run_id::text AS run_id,%s AS campaign,b.records,b.audit_state AS state
                FROM ecc_public.batches b JOIN ecc_public.runs r ON r.run_id=b.run_id
                WHERE r.account_id=%s ORDER BY b.created_at DESC LIMIT 20
            """, (CAMPAIGN, account_id)).fetchall()
            if include_generic:
                generic_runs = conn.execute("""
                    SELECT r.id::text AS id,n.campaign_id AS campaign,
                      (n.manifest->'walk'->>'dp_bits')::int AS dp_bits,k.label AS key_label,
                      r.created_at,r.last_seen_at,r.suspended_at,r.closed_at,
                      'v2' AS protocol,r.last_ping_at,r.health,
                      r.total_records AS points,b.last_hour,b.last_day,b.last_batch_at,
                      count(*) OVER () AS all_runs,
                      count(*) FILTER (WHERE r.suspended_at IS NULL AND r.closed_at IS NULL
                        AND r.last_seen_at>=now()-interval '15 minutes') OVER () AS all_active,
                      coalesce(sum(r.total_records) OVER (),0) AS all_points,
                      coalesce(sum(b.last_hour) OVER (),0) AS all_last_hour,
                      coalesce(sum(b.last_day) OVER (),0) AS all_last_day
                    FROM ecc_public.dp_runs r
                    JOIN ecc_public.dp_namespaces n ON n.id=r.namespace_id
                    JOIN ecc_public.api_keys k ON k.id=r.key_id
                    CROSS JOIN LATERAL (
                      SELECT coalesce(sum(records) FILTER (WHERE created_at>=now()-interval '1 hour'),0) AS last_hour,
                        coalesce(sum(records) FILTER (WHERE created_at>=now()-interval '24 hours'),0) AS last_day,
                        max(created_at) AS last_batch_at
                      FROM ecc_public.dp_batches
                      WHERE run_id=r.id AND state IN ('admitted','verified','indexed')) b
                    WHERE r.account_id=%s AND (%s::text IS NULL OR r.id::text=%s)
                      AND (%s::text IS NULL OR %s='v2')
                    ORDER BY r.last_seen_at DESC LIMIT %s
                """, (account_id, run_id, run_id, protocol, protocol, limit)).fetchall()
                groups.append(generic_runs)
                runs = runs + generic_runs
                recent += conn.execute("""
                    SELECT b.created_at,b.run_id::text AS run_id,n.campaign_id AS campaign,b.records,b.state
                    FROM ecc_public.dp_batches b
                    JOIN ecc_public.dp_runs r ON r.id=b.run_id
                    JOIN ecc_public.dp_namespaces n ON n.id=b.namespace_id
                    WHERE r.account_id=%s AND b.state NOT IN ('reserved','expired')
                    ORDER BY b.created_at DESC LIMIT 20
                """, (account_id,)).fetchall()
            now = conn.execute("SELECT now() AS now").fetchone()["now"]
        for run in runs:
            age = (now - run["last_seen_at"]).total_seconds()
            run["state"] = ("suspended" if run["suspended_at"] else "closed" if run["closed_at"]
                            else "active" if age < 900 else "idle" if age < 86400 else "stopped")
            run["points_per_hour"] = round(run["last_day"] / 24, 1)
            log_length = -sigma_dp_log2(run["dp_bits"]) if run["protocol"] == "v1" else run["dp_bits"]
            ops = run["last_day"] * 2 ** log_length / 86400
            run["operations_per_second_log2"] = round(math.log2(ops), 2) if ops else None
            self.describe_health(run, now)
        order = {"active": 0, "idle": 1, "stopped": 2, "closed": 3, "suspended": 4}
        runs.sort(key=lambda run: (order[run["state"]], -run["last_seen_at"].timestamp()))
        recent.sort(key=lambda batch: batch["created_at"], reverse=True)
        # Window aggregates cover every account run before either display limit.
        totals = {key: sum(int(group[0][key]) for group in groups if group)
                  for key in ("all_runs", "all_active", "all_points", "all_last_day", "all_last_hour")}
        return {"runs": runs[:limit], "recent": recent[:20],
                "total_runs": totals["all_runs"],
                "active_runs": totals["all_active"],
                "points": totals["all_points"],
                "points_per_hour": round(totals["all_last_day"] / 24, 1),
                "points_last_hour": totals["all_last_hour"]}

    @staticmethod
    def describe_health(run: dict, now: datetime) -> None:
        ping = run["last_ping_at"]
        run["health_state"] = (
            "Suspended" if run["suspended_at"] else "Closed" if run["closed_at"] else
            "Reporting unavailable" if ping is None else
            "Disconnected" if (now - ping).total_seconds() >= 180 else
            {"computing": "Computing", "upload_retry": "Upload trouble",
             "backpressure": "Upload backlog", "starting": "Starting"}.get(
                 run["health"].get("state"), "Connected"))

    def record_heartbeat(self, key: dict, payload: dict) -> None:
        """Run-scoped, bounded telemetry; never used as evidence of mathematical work."""
        if not isinstance(payload, dict) or set(payload) - {
                "protocol", "run_id", "version", "platform", "backend", "state"}:
            raise Rejected(400, "invalid health report")
        protocol = payload.get("protocol")
        run_id = payload.get("run_id")
        if protocol == "v1":
            raise Rejected(410, "protocol 1 is retired; run a protocol 2 worker")
        if protocol != "v2" or not isinstance(run_id, str):
            raise Rejected(400, "invalid worker identity")
        try:
            identity = UUID(run_id)
        except (ValueError, TypeError):
            raise Rejected(400, "invalid worker identity") from None
        health = {k: payload[k] for k in ("version", "platform", "backend", "state") if k in payload}
        if any(not isinstance(v, str) or not 1 <= len(v) <= 80
               or any(ord(c) < 32 for c in v) for v in health.values()):
            raise Rejected(400, "invalid health report")
        if health.get("state") not in ("starting", "computing", "upload_retry", "backpressure"):
            raise Rejected(400, "invalid worker state")
        with self.db.connection() as conn:
            row = conn.execute("""
                UPDATE ecc_public.dp_runs SET last_ping_at=now(),health=%s
                WHERE id=%s AND account_id=%s AND key_id=%s
                  AND suspended_at IS NULL AND closed_at IS NULL RETURNING id
            """, (Jsonb(health), identity, key["account_id"], key["id"])).fetchone()
            if not row:
                raise Rejected(404, "worker unavailable")

    def worker_detail(self, account_id: int, protocol: str, run_id: str, *, include_generic: bool) -> dict:
        if protocol not in ("v1", "v2") or (protocol == "v2" and not include_generic):
            raise Rejected(404, "worker not found")
        result = self.account_runs(account_id, include_generic=include_generic,
                                   run_id=run_id, protocol=protocol, limit=1)
        if not result["runs"]:
            raise Rejected(404, "worker not found")
        run = result["runs"][0]
        table = "batches" if protocol == "v1" else "dp_batches"
        state = "audit_state" if protocol == "v1" else "state"
        finished = "audit_finished_at" if protocol == "v1" else "verified_counted_at"
        pending = ("(audit_state='pending' OR "
                   "(audit_state IN ('sampled','not_selected') AND indexed_at IS NULL))"
                   if protocol == "v1" else "state IN ('admitted','verified')")
        good = "'sampled'" if protocol == "v1" else "'verified','indexed'"
        identity = int(run_id) if protocol == "v1" else UUID(run_id)
        with self.db.connection() as conn:
            summary = conn.execute(f"""
                SELECT count(*) AS batches,
                  count(*) FILTER (WHERE {pending}) AS pending,
                  count(*) FILTER (WHERE {state}='unverified') AS unresolved,
                  count(*) FILTER (WHERE {state} IN ('failed','quarantined')) AS failed,
                  count(*) FILTER (WHERE {state} IN ({good})) AS checked,
                  count(*) FILTER (WHERE indexed_at IS NOT NULL) AS indexed,
                  min(created_at) FILTER (WHERE {pending}) AS oldest_pending_at,
                  max({finished}) FILTER (WHERE {state} IN ({good})) AS last_checked_at
                FROM ecc_public.{table} WHERE run_id=%s
            """, (identity,)).fetchone()
            batches = conn.execute(f"""
                SELECT id::text,records,created_at,{state} AS state,indexed_at
                FROM ecc_public.{table} WHERE run_id=%s ORDER BY created_at DESC,id DESC LIMIT 20
            """, (identity,)).fetchall()
        run.update(summary)
        run["batches_recent"] = batches
        run["verification_state"] = ("Needs attention" if run["failed"] or run["unresolved"] else
            "Waiting for checks" if run["pending"] else "Up to date" if run["batches"] else "No submissions yet")
        return run

    def create_key(self, account_id: int, label: str, scope: str = "worker") -> str:
        """Issue a key. ``scope`` is ``worker`` (runs, uploads, heartbeats and
        reading the account) or ``account`` (also creating and revoking keys)."""
        label = label.strip()
        if not 1 <= len(label) <= 80:
            raise Rejected(400, "key name must be 1 to 80 characters")
        if scope not in KEY_SCOPES:
            raise Rejected(400, "scope must be worker or account")
        key_id, value, digest = generate_key(self.settings.key_pepper)
        with self.db.connection() as conn:
            account = conn.execute("SELECT suspended_at FROM ecc_public.accounts WHERE github_id=%s FOR UPDATE",
                                   (account_id,)).fetchone()
            if not account or account["suspended_at"]:
                raise Rejected(403, "account is unavailable")
            recent = conn.execute("""
                SELECT EXISTS(SELECT 1 FROM ecc_public.api_keys
                              WHERE account_id=%s AND created_at > now()-interval '1 minute') AS recent
            """, (account_id,)).fetchone()["recent"]
            if recent:
                raise Rejected(429, "wait one minute before creating another key", 60)
            conn.execute("""
                INSERT INTO ecc_public.api_keys(id,account_id,label,digest,scope)
                VALUES (%s,%s,%s,%s,%s)
            """, (key_id, account_id, label, digest, scope))
        return value

    def revoke_key(self, account_id: int, key_id: str) -> None:
        with self.db.connection() as conn:
            row = conn.execute("""
                UPDATE ecc_public.api_keys SET revoked_at=coalesce(revoked_at,now())
                WHERE id=%s AND account_id=%s RETURNING id
            """, (key_id, account_id)).fetchone()
            if not row:
                raise Rejected(404, "key not found")
            conn.execute("""
                UPDATE ecc_public.runs SET suspended_at=coalesce(suspended_at,now())
                WHERE key_id=%s
            """, (key_id,))
            conn.execute("""
                UPDATE ecc_public.dp_runs SET suspended_at=coalesce(suspended_at,now())
                WHERE key_id=%s
            """, (key_id,))

    def authenticate(self, bearer: str, cost: int = 1, *, heartbeat: bool = False) -> dict:
        parsed = parse_and_digest(self.settings.key_pepper, bearer)
        if not parsed:
            raise Rejected(401, "invalid API key")
        key_id, digest = parsed
        with self.db.connection() as conn:
            row = conn.execute("""
                SELECT k.id,k.account_id,k.digest,k.revoked_at,k.scope,a.suspended_at
                FROM ecc_public.api_keys k JOIN ecc_public.accounts a ON a.github_id=k.account_id
                WHERE k.id=%s FOR UPDATE OF k
            """, (key_id,)).fetchone()
            if not row or not same_digest(bytes(row["digest"]), digest) or row["revoked_at"] or row["suspended_at"]:
                raise Rejected(401, "invalid API key")
            # Atomic, credential-level token bucket. A single 1 MiB batch costs 16 tokens.
            limited = conn.execute("""
                UPDATE ecc_public.api_keys
                SET tokens=least(240, tokens + greatest(0,extract(epoch from now()-token_updated_at))*4)-%s,
                    token_updated_at=now(),
                    last_used_at=CASE WHEN %s THEN last_used_at ELSE greatest(last_used_at,now()) END,
                    last_ping_at=CASE WHEN %s THEN greatest(last_ping_at,now()) ELSE last_ping_at END
                WHERE id=%s AND least(240, tokens + greatest(0,extract(epoch from now()-token_updated_at))*4)>=%s
                  AND revoked_at IS NULL
                RETURNING id
            """, (cost, heartbeat, heartbeat, key_id, cost)).fetchone()
            if not limited:
                raise Rejected(429, "API key rate limit exceeded", 15)
            return {"id": key_id, "account_id": row["account_id"], "scope": row["scope"]}

    def _charge_daily_bytes(self, conn, key: dict, length: int) -> None:
        # The former three-key cap bounded total account uploads indirectly.
        # Keep that same aggregate ceiling when accounts can issue more keys.
        account_quota = conn.execute("""
            INSERT INTO ecc_public.account_usage_day(account_id,day,bytes)
            SELECT %s,current_date,%s WHERE %s<=%s
            ON CONFLICT(account_id,day) DO UPDATE
              SET bytes=ecc_public.account_usage_day.bytes+excluded.bytes
            WHERE ecc_public.account_usage_day.bytes+excluded.bytes<=%s
            RETURNING bytes
        """, (key["account_id"], length, length, 3 * self.settings.max_key_bytes_per_day,
              3 * self.settings.max_key_bytes_per_day)).fetchone()
        if not account_quota:
            raise Rejected(429, "account daily upload quota reached", 3600)
        quota = conn.execute("""
            INSERT INTO ecc_public.key_usage_day(key_id,day,bytes)
            SELECT %s,current_date,%s WHERE %s<=%s
            ON CONFLICT(key_id,day) DO UPDATE SET bytes=ecc_public.key_usage_day.bytes+excluded.bytes
            WHERE ecc_public.key_usage_day.bytes+excluded.bytes<=%s
            RETURNING bytes
        """, (key["id"], length, length, self.settings.max_key_bytes_per_day,
              self.settings.max_key_bytes_per_day)).fetchone()
        if not quota:
            raise Rejected(429, "daily upload quota reached", 3600)
