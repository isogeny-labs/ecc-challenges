"""RedisSQS against a fakeredis server: SQS shape, blocking, and redelivery."""
from __future__ import annotations

import time

import pytest

fakeredis = pytest.importorskip("fakeredis")

from ecc_challenges import redis_queue  # noqa: E402


@pytest.fixture()
def sqs(monkeypatch):
    server = fakeredis.FakeServer()
    monkeypatch.setattr(redis_lib := redis_queue.redis_lib.Redis, "from_url",
                        staticmethod(lambda *a, **k: fakeredis.FakeRedis(server=server, decode_responses=True)))
    del redis_lib
    return redis_queue.RedisSQS("redis://fake/0")


Q = "http://local/000000000000/audit"


def test_send_receive_delete_roundtrip(sqs):
    sqs.send_message(QueueUrl=Q, MessageBody='{"batch_id": 7}')
    got = sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1)
    [message] = got["Messages"]
    assert message["Body"] == '{"batch_id": 7}'
    sqs.delete_message(QueueUrl=Q, ReceiptHandle=message["ReceiptHandle"])
    # Acked messages are gone for good.
    assert sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1,
                               VisibilityTimeout=0) == {}


def test_empty_queue_blocks_then_returns_empty(sqs):
    start = time.monotonic()
    assert sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1) == {}
    assert time.monotonic() - start >= 0.9


def test_unacked_message_is_reclaimed_after_visibility_timeout(sqs):
    sqs.send_message(QueueUrl=Q, MessageBody='{"lead_id": 3}')
    first = sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1)["Messages"][0]
    # Not acked; a later poll with a zero visibility timeout reclaims it,
    # which is how a crashed worker's messages come back.
    second = sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1,
                                 VisibilityTimeout=0)["Messages"][0]
    assert second["ReceiptHandle"] == first["ReceiptHandle"]
    assert second["Body"] == '{"lead_id": 3}'


def test_acked_message_is_not_reclaimed(sqs):
    sqs.send_message(QueueUrl=Q, MessageBody="x")
    message = sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1)["Messages"][0]
    sqs.delete_message(QueueUrl=Q, ReceiptHandle=message["ReceiptHandle"])
    assert sqs.receive_message(QueueUrl=Q, WaitTimeSeconds=1,
                               VisibilityTimeout=0) == {}


def test_queue_url_name_mapping():
    assert redis_queue._key("http://localstack:4566/000000000000/collision") == "ecc-queue:collision"
    with pytest.raises(ValueError):
        redis_queue._key("http://host/bad name")
