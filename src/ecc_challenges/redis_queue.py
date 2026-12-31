"""Redis Streams behind the small SQS surface the platform uses.

The whole codebase makes exactly three SQS calls: ``send_message``,
``receive_message`` (long poll, one message) and ``delete_message``. This
module maps them onto Redis Streams (XADD / XREADGROUP / XACK) so the web
tier and queue workers can run against the compose stack's Redis service
instead of the LocalStack SQS emulator, whose state dies with every host
restart. Redis with ``appendonly yes`` keeps stream and pending-entry state
across container and VM restarts on the boot disk.

QueueUrl compatibility: the last path segment is the queue name
(``audit``/``index``/``collision``); it becomes stream key
``ecc-queue:<name>`` with one consumer group ``workers`` created on first
use, mirroring the bootstrap the LocalStack init did by hand.

Visibility timeouts: SQS callers pass 2–4 hour visibility timeouts because a
single audit or resolve can run that long. A stream pending entry has no
deadline, so each ``receive_message`` first reclaims entries idle longer
than the caller's visibility timeout with XAUTOCLAIM before blocking for
new ones. A crashed worker's messages are reclaimed by the next poll of any
worker in the group; every consumer is idempotent, so redelivery is safe.

Configuration: ``QUEUE_BACKEND=redis`` and ``REDIS_URL`` (default
``redis://localhost:6379/0``).
"""

from __future__ import annotations

import os
import uuid

import redis as redis_lib

GROUP = "workers"


def _key(queue_url: str) -> str:
    name = queue_url.rstrip("/").rsplit("/", 1)[-1]
    if not name or not all(ch.isalnum() or ch in "-_" for ch in name):
        raise ValueError(f"cannot map queue URL to a stream key: {queue_url!r}")
    return f"ecc-queue:{name}"


class RedisSQS:
    """SQS-shaped facade over Redis Streams."""

    def __init__(self, url: str | None = None) -> None:
        self._redis = redis_lib.Redis.from_url(
            url or os.environ.get("REDIS_URL", "redis://localhost:6379/0"),
            decode_responses=True)
        self._consumer = f"{os.uname().nodename}-{uuid.uuid4().hex[:8]}"

    def _ensure(self, key: str) -> None:
        try:
            self._redis.xgroup_create(key, GROUP, id="0", mkstream=True)
        except redis_lib.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    # -- the three SQS calls the platform makes ----------------------------

    def send_message(self, QueueUrl: str, MessageBody: str):  # noqa: N803 - boto3 shape
        key = _key(QueueUrl)
        self._ensure(key)
        message_id = self._redis.xadd(key, {"body": MessageBody})
        return {"MessageId": message_id}

    def receive_message(self, QueueUrl: str, MaxNumberOfMessages: int = 1,  # noqa: N803
                        WaitTimeSeconds: int = 20, VisibilityTimeout: int = 600):
        key = _key(QueueUrl)
        self._ensure(key)
        messages = []
        # Reclaim entries idle past the visibility timeout: slow workers and,
        # after a restart, everything a dead process left pending.
        _next, claimed, _deleted = self._redis.xautoclaim(
            key, GROUP, self._consumer,
            min_idle_time=VisibilityTimeout * 1000, start_id="0-0",
            count=MaxNumberOfMessages)
        for message_id, fields in claimed:
            messages.append({"Body": fields["body"],
                             "ReceiptHandle": message_id,
                             "MessageId": message_id})
        if not messages:
            rows = self._redis.xreadgroup(GROUP, self._consumer, {key: ">"},
                                          count=MaxNumberOfMessages,
                                          block=WaitTimeSeconds * 1000)
            for _stream, entries in rows or []:
                for message_id, fields in entries:
                    messages.append({"Body": fields["body"],
                                     "ReceiptHandle": message_id,
                                     "MessageId": message_id})
        return {"Messages": messages} if messages else {}

    def delete_message(self, QueueUrl: str, ReceiptHandle: str):  # noqa: N803
        self._redis.xack(_key(QueueUrl), GROUP, ReceiptHandle)
        return {}


def queue_client(settings=None):
    """The platform's queue client: Redis when QUEUE_BACKEND=redis, else SQS."""
    if os.environ.get("QUEUE_BACKEND", "sqs").lower() == "redis":
        return RedisSQS()
    import boto3  # local import: the Redis path never needs AWS clients
    region = getattr(settings, "region", None) or os.environ.get("AWS_REGION", "us-west-2")
    return boto3.client("sqs", region_name=region)
