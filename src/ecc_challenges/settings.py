"""Fail-closed runtime configuration; credentials are never logged."""

from __future__ import annotations

from dataclasses import dataclass
import os
import re
from urllib.parse import quote, urlencode, urlparse

# GitHub client IDs take the modern `Iv23…`/`Ov23…` form or the older
# `Iv1.<16 hex>` one. Matching the shape, rather than only checking that the
# value is non-empty, is what keeps a placeholder such as "not-configured" from
# reaching contributors as a sign-in link no GitHub app will answer.
GITHUB_CLIENT_ID_PATTERN = r"(?:[IO]v23[A-Za-z0-9]{16}|Iv1\.[0-9a-f]{16})"
GITHUB_CLIENT_SECRET_LENGTH = 40


@dataclass(frozen=True)
class Settings:
    database_url: str
    bucket: str
    audit_queue_url: str
    index_queue_url: str
    region: str
    key_pepper: str
    session_secret: str
    github_client_id: str
    github_client_secret: str
    public_origin: str
    run_id_start: int
    run_id_end: int
    stream_id: str
    replay_binary: str
    max_pending_batches: int
    max_key_bytes_per_day: int
    collision_queue_url: str = ""
    solver_binary: str = "/opt/ecc/ecc2k130-cpu"
    max_account_runs_lifetime: int = 64
    public_worker_image: str = ""
    public_cpu_worker_image: str = ""
    multicurve_enabled: bool = False
    point_index_table: str = ""
    point_index_mode: str = "dynamodb"
    point_index_merge_seconds: int = 3600
    multicurve_canary_keys: tuple[str, ...] = ()
    # The negation-class walk is a separate, default-off release gate.
    multicurve_negation_enabled: bool = False
    multicurve_negation_canary_keys: tuple[str, ...] = ()
    compatibility_binary: str = "/opt/ecc/sigma-compatibility"

    @classmethod
    def from_env(cls, *, web: bool = True) -> "Settings":
        get = os.environ.get
        database_url = get("DATABASE_URL", "")
        if not database_url and all(get(name) for name in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")):
            query = urlencode({"sslmode": "verify-full", "sslrootcert": get("DB_CA_PATH", "/app/rds-ca.pem")})
            database_url = (f"postgresql://{quote(get('DB_USER'), safe='')}:{quote(get('DB_PASSWORD'), safe='')}"
                            f"@{get('DB_HOST')}:5432/{quote(get('DB_NAME'), safe='')}?{query}")
        result = cls(
            database_url=database_url,
            bucket=get("ECC_BUCKET", ""),
            audit_queue_url=get("AUDIT_QUEUE_URL", ""),
            index_queue_url=get("INDEX_QUEUE_URL", ""),
            region=get("AWS_REGION", "us-west-2"),
            key_pepper=get("KEY_PEPPER", ""),
            session_secret=get("SESSION_SECRET", ""),
            github_client_id=get("GITHUB_CLIENT_ID", ""),
            github_client_secret=get("GITHUB_CLIENT_SECRET", ""),
            public_origin=get("PUBLIC_ORIGIN", "https://ecc-challenges.com"),
            run_id_start=int(get("RUN_ID_START", "50000")),
            run_id_end=int(get("RUN_ID_END", "65534")),
            stream_id=get("PUBLIC_STREAM_ID", "ecc-challenges-v1"),
            replay_binary=get("REPLAY_BINARY", "/opt/ecc/replay"),
            max_pending_batches=int(get("MAX_PENDING_BATCHES", "100000")),
            max_key_bytes_per_day=int(get("MAX_KEY_BYTES_PER_DAY", str(5 * 1024**3))),
            collision_queue_url=get("COLLISION_QUEUE_URL", ""),
            solver_binary=get("SOLVER_BINARY", "/opt/ecc/ecc2k130-cpu"),
            max_account_runs_lifetime=int(get("MAX_ACCOUNT_RUNS_LIFETIME", "64")),
            public_worker_image=get("PUBLIC_WORKER_IMAGE", ""),
            public_cpu_worker_image=get("PUBLIC_CPU_WORKER_IMAGE", ""),
            multicurve_enabled=get("MULTICURVE_ENABLED", "false").lower() == "true",
            point_index_table=get("POINT_INDEX_TABLE", ""),
            point_index_mode=get("POINT_INDEX_MODE", "dynamodb"),
            point_index_merge_seconds=int(get("POINT_INDEX_MERGE_SECONDS", "3600")),
            multicurve_canary_keys=tuple(v.strip() for v in get("MULTICURVE_CANARY_KEYS", "").split(",") if v.strip()),
            multicurve_negation_enabled=get("MULTICURVE_NEGATION_ENABLED", "false").lower() == "true",
            multicurve_negation_canary_keys=tuple(v.strip() for v in get("MULTICURVE_NEGATION_CANARY_KEYS", "").split(",") if v.strip()),
            compatibility_binary=get("COMPATIBILITY_BINARY", "/opt/ecc/sigma-compatibility"),
        )
        required = ["database_url", "bucket", "audit_queue_url", "index_queue_url"]
        if web:
            required.extend(["github_client_id", "github_client_secret", "public_worker_image"])
        for name in required:
            if not getattr(result, name):
                raise ValueError(f"{name} is required")
        if web and (len(result.key_pepper) < 32 or len(result.session_secret) < 32):
            raise ValueError("KEY_PEPPER and SESSION_SECRET need at least 32 characters")
        if web and not re.fullmatch(GITHUB_CLIENT_ID_PATTERN, result.github_client_id):
            raise ValueError("GITHUB_CLIENT_ID must be a GitHub client ID, not a placeholder")
        if web and len(result.github_client_secret) < GITHUB_CLIENT_SECRET_LENGTH:
            raise ValueError(
                f"GITHUB_CLIENT_SECRET must be a GitHub client secret of at least "
                f"{GITHUB_CLIENT_SECRET_LENGTH} characters, not a placeholder")
        if not (1 <= result.run_id_start <= result.run_id_end <= 65534):
            raise ValueError("invalid 16-bit run ID range")
        if result.point_index_mode not in ("dynamodb", "compact"):
            raise ValueError("POINT_INDEX_MODE must be dynamodb or compact")
        if not 10 <= result.point_index_merge_seconds <= 86400:
            raise ValueError("POINT_INDEX_MERGE_SECONDS must be between 10 and 86400")
        if web and not re.fullmatch(
            r"(?:public\.ecr\.aws/[A-Za-z0-9_-]+|ghcr\.io/(?:aburan28|isogeny-labs))/ecc-challenges-worker@sha256:[0-9a-f]{64}",
            result.public_worker_image,
        ):
            raise ValueError("PUBLIC_WORKER_IMAGE must be a pinned public worker digest")
        if result.max_account_runs_lifetime < 1:
            raise ValueError("MAX_ACCOUNT_RUNS_LIFETIME must be positive")
        if result.public_cpu_worker_image and not re.fullmatch(
            r"(?:public\.ecr\.aws/[A-Za-z0-9_-]+|ghcr\.io/(?:aburan28|isogeny-labs))/ecc-challenges-worker-cpu@sha256:[0-9a-f]{64}",
            result.public_cpu_worker_image,
        ):
            raise ValueError("PUBLIC_CPU_WORKER_IMAGE must be a pinned public CPU worker digest")
        if any(not re.fullmatch(r"[0-9a-f]{24}", value) for value in result.multicurve_canary_keys):
            raise ValueError("MULTICURVE_CANARY_KEYS must contain key IDs, never bearer values")
        if any(not re.fullmatch(r"[0-9a-f]{24}", value) for value in result.multicurve_negation_canary_keys):
            raise ValueError("MULTICURVE_NEGATION_CANARY_KEYS must contain key IDs, never bearer values")
        parsed = urlparse(result.public_origin)
        if parsed.scheme != "https" or parsed.path not in ("", "/") or parsed.query:
            raise ValueError("PUBLIC_ORIGIN must be an HTTPS origin")
        if "sslmode=disable" in result.database_url:
            raise ValueError("database TLS cannot be disabled")
        return result
