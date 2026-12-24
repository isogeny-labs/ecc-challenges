"""Small bounded PostgreSQL pool. Schema changes are explicit migrations.

Every timeout here exists to turn an unreachable database into a fast, honest
failure. Without them a stopped database or a closed security group leaves
each connect attempt hanging on the kernel's TCP retries, the pool hands that
wait to its callers, and a site whose static pages are perfectly healthy
answers nothing at all for half a minute per request.
"""

from __future__ import annotations

from contextlib import contextmanager
import logging

from psycopg import OperationalError
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool, PoolClosed, PoolTimeout

LOG = logging.getLogger(__name__)

# What "the database is not answering" looks like from a caller: no connection
# arrived inside the wait, the pool is not open, or the connection failed or
# was lost. Callers map these to a retry rather than to a fault of their own:
# the web tier answers 503 with Retry-After, the queue workers pause.
UNAVAILABLE = (PoolTimeout, PoolClosed, OperationalError)


def unavailable(exc: BaseException) -> bool:
    """Whether this exception means the database could not be reached."""
    return isinstance(exc, UNAVAILABLE)

# libpq gives up on a connect attempt after this long. A host that drops
# packets rather than refusing them otherwise hangs for minutes, and the pool
# never gets to report the fault.
CONNECT_TIMEOUT_S = 3
# How long a caller waits for a pooled connection before failing. The pool's
# own default is 30 s: long enough that an outage reads as a hung site rather
# than a broken dependency, and long enough to pin a request thread per page.
POOL_TIMEOUT_S = 5.0
# Bound on the first connection at startup. A database that is down must not
# keep the web tier from booting and serving what needs no query.
OPEN_TIMEOUT_S = 5.0


class Database:
    def __init__(self, dsn: str, max_size: int = 4, statement_timeout_ms: int = 30000, *,
                 connect_timeout_s: int = CONNECT_TIMEOUT_S,
                 pool_timeout_s: float = POOL_TIMEOUT_S,
                 open_timeout_s: float = OPEN_TIMEOUT_S):
        self.open_timeout_s = open_timeout_s
        kwargs = {"row_factory": dict_row, "autocommit": False,
                  "options": (f"-c statement_timeout={statement_timeout_ms} "
                              "-c idle_in_transaction_session_timeout=45000")}
        # A connect_timeout spelled out in the DSN wins; libpq clamps to 2 s.
        if "connect_timeout" not in dsn:
            kwargs["connect_timeout"] = connect_timeout_s
        self.pool = ConnectionPool(
            conninfo=dsn,
            min_size=1,
            max_size=max_size,
            open=False,
            timeout=pool_timeout_s,
            # Hand out a connection only after checking it still works, so a
            # database restart costs one discarded socket rather than a failed
            # upload on a connection that died while it sat idle.
            check=ConnectionPool.check_connection,
            kwargs=kwargs,
        )

    def open(self) -> None:
        """Open the pool, without making a reachable database a boot requirement.

        `pool.wait()` would close the pool when the first connection does not
        arrive in time, leaving a web task that can never recover. Probing with
        a bounded checkout instead leaves the pool open and reconnecting in the
        background, so the site returns on its own when the database does.
        """
        self.pool.open(wait=False)
        try:
            with self.pool.connection(timeout=self.open_timeout_s) as conn:
                conn.execute("SELECT 1")
        except Exception as exc:
            LOG.warning("database not ready at startup (%s); serving without it until it connects",
                        type(exc).__name__)

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def connection(self, timeout: float | None = None):
        """A pooled connection, waiting at most `timeout` seconds for a free one."""
        with self.pool.connection(timeout=timeout) as conn:
            yield conn
