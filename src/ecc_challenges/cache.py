"""Single-flight read caches that keep serving the last good value.

Every public page reads a small snapshot out of the gateway database. When
that database is unreachable, each of those reads waits for the pool, fails,
and the page loses its figures: one component's outage takes the whole site's
content with it, and the retries pin a request thread and a pool slot each.

A `LastGood` bounds that. One caller refreshes at a time and the rest wait for
its result instead of opening their own connection; a failed read is not
retried for `retry_seconds`, so an outage costs one attempt per window rather
than one per request; and the last value that was read successfully keeps
being served, marked stale with its age, until `stale_seconds` have passed.
Marking matters more than serving: a figure presented as current when it is an
hour old is worse than no figure at all.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from threading import Lock
from time import monotonic

LOG = logging.getLogger(__name__)

# One refresh attempt per window while the database is down. Each attempt
# costs a pool slot and a threadpool thread for as long as the pool waits.
RETRY_SECONDS = 5.0
# Past this age a stored reading is not worth publishing, even marked.
STALE_SECONDS = 86_400.0


class Unavailable(RuntimeError):
    """The read failed and no recent value is left to serve in its place."""


class LastGood:
    """Cache one dict-valued read, serving the last good copy through an outage."""

    def __init__(self, ttl_seconds: float, *, retry_seconds: float = RETRY_SECONDS,
                 stale_seconds: float = STALE_SECONDS, name: str = "snapshot") -> None:
        self.ttl_seconds = ttl_seconds
        self.retry_seconds = retry_seconds
        self.stale_seconds = stale_seconds
        self.name = name
        self._lock = Lock()
        self._value: dict | None = None
        self._read_at = 0.0
        self._expired = False
        self._failed_at: float | None = None

    def read(self, load: Callable[[], dict]) -> dict:
        """Return a fresh value, or the last good one marked with its age."""
        with self._lock:
            now = monotonic()
            if self._value is not None and not self._expired and now - self._read_at < self.ttl_seconds:
                return _marked(self._value, 0.0)
            if self._failed_at is not None and now - self._failed_at < self.retry_seconds:
                return self._last_good(now)
            try:
                value = load()
            except Exception as exc:
                self._failed_at = monotonic()
                LOG.warning("%s read failed: %s", self.name, type(exc).__name__)
                return self._last_good(self._failed_at)
            self._value, self._read_at = value, monotonic()
            self._expired, self._failed_at = False, None
            return _marked(value, 0.0)

    def invalidate(self) -> None:
        """Require a refresh on the next read, keeping the last good value.

        The stored copy stays available as the stale fallback: a visibility
        change must not cost the site its figures if the refresh then fails.
        """
        with self._lock:
            self._expired, self._failed_at = True, None

    def _last_good(self, now: float) -> dict:
        age = now - self._read_at
        if self._value is None or age > self.stale_seconds:
            raise Unavailable(f"{self.name} is unavailable")
        return _marked(self._value, age)


def _marked(value: dict, age: float) -> dict:
    """A shallow copy carrying its own freshness; the cached value is never mutated."""
    return {**value, "stale": age > 0, "stale_seconds": int(age)}
