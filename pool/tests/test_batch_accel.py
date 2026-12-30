"""Equivalence, boundary, and batched transaction tests for `eccpool` native Rust
acceleration and single-transaction batch submission."""
from __future__ import annotations

from contextlib import contextmanager
import os
import secrets
import shutil

import pytest

from conftest import admin_headers, create_job, issue_key
from eccpool import _rust_accel
from eccpool.walk import WalkResult, replay_segment, run_walk
from eccpool.worker import share_json, spec_from_job


@contextmanager
def python_fallback_only(monkeypatch):
    monkeypatch.setenv("ECC_ACCEL_DISABLE", "1")
    yield
    monkeypatch.delenv("ECC_ACCEL_DISABLE", raising=False)


def test_pool_rust_accel_loaded():
    if os.environ.get("ECC_ACCEL_DISABLE") == "1" or shutil.which("cargo") is None:
        pytest.skip("Rust accelerator disabled or cargo unavailable")
    assert _rust_accel.get_lib() is not None


def test_curve_and_replay_segment_rust_vs_python_equivalence(make_app, curve, secret_k, monkeypatch):
    c = make_app(probation_shares=0, audit_rate=0)
    job = create_job(c, curve, secret_k, dp_bits=6)
    spec = spec_from_job(job)

    # Scalar multiplication & mul2_equals edge cases (zero, one, n-1, n, inverse points, doubling)
    for a, b in [(0, 0), (1, 0), (0, 1), (2, 0), (1, 1), (curve.n - 1, 0), (curve.n, 0), (17, 29)]:
        pt_rust = curve.mul2(a, b, spec.Q)
        with python_fallback_only(monkeypatch):
            pt_py = curve.mul2(a, b, spec.Q)
        assert pt_rust == pt_py
        if pt_rust is not None:
            assert curve.mul2_equals(a, b, spec.Q, pt_rust)
            bad = (pt_rust[0], (pt_rust[1] + 1) % curve.p)
            assert not curve.mul2_equals(a, b, spec.Q, bad)
            with python_fallback_only(monkeypatch):
                assert curve.mul2_equals(a, b, spec.Q, pt_py)
                assert not curve.mul2_equals(a, b, spec.Q, bad)

    # Replay segment equivalence across:
    # 1. Valid intermediate and final DP segments
    # 2. Early DP failure (walking past a DP)
    # 3. Missing end DP failure (`expect_dp_at_end=True` when stopping 1 step early)
    # 4. Point-at-infinity detection (`P = -R_idx`)
    res = None
    for idx in range(200):
        res = run_walk(spec, "testkey", f"nonce{idx}")
        if res is not None and res.length >= spec.checkpoint_interval + 2:
            break
    assert res is not None
    _, _, start = spec.start("testkey", res.nonce)
    anchors = [start] + res.checkpoints + [res.dp]

    for seg in range(spec.n_segments(res.length)):
        lo, hi = spec.segment_bounds(res.length, seg)
        last = seg == spec.n_segments(res.length) - 1
        r_out = replay_segment(spec, anchors[seg], hi - lo, expect_dp_at_end=last)
        with python_fallback_only(monkeypatch):
            p_out = replay_segment(spec, anchors[seg], hi - lo, expect_dp_at_end=last)
        assert r_out == p_out == (anchors[seg + 1], None)

    # Early DP detection: walk 1 step past the DP
    last_seg = spec.n_segments(res.length) - 1
    lo, hi = spec.segment_bounds(res.length, last_seg)
    r_early = replay_segment(spec, anchors[last_seg], (hi - lo) + 1, expect_dp_at_end=True)
    with python_fallback_only(monkeypatch):
        p_early = replay_segment(spec, anchors[last_seg], (hi - lo) + 1, expect_dp_at_end=True)
    assert r_early == p_early
    assert r_early[1] == f"distinguished point reached early (step {hi - lo} of {(hi - lo) + 1})"

    # Missing end DP detection: stop 1 step short when hi - lo >= 2
    if hi - lo >= 2:
        r_short = replay_segment(spec, anchors[last_seg], (hi - lo) - 1, expect_dp_at_end=True)
        with python_fallback_only(monkeypatch):
            p_short = replay_segment(spec, anchors[last_seg], (hi - lo) - 1, expect_dp_at_end=True)
        assert r_short == p_short
        assert r_short[1] == "segment end is not distinguished"


def test_batched_submit_handles_intra_batch_duplicates_copied_dps_and_mid_batch_strikes(
    make_app, curve, secret_k,
):
    c = make_app(probation_shares=0, audit_rate=0, max_strikes=3)
    token, h = issue_key(c, shares_per_minute=10_000, share_burst=100)
    key_id = token.split("_")[1]
    job = create_job(c, curve, secret_k, dp_bits=6)
    spec = spec_from_job(job)

    valid = []
    while len(valid) < 3:
        w = run_walk(spec, key_id, secrets.token_hex(8))
        if w is not None:
            valid.append(share_json(w))

    # Same-batch duplicate nonce (identical result -> duplicate) + same-batch copied DP under new nonce -> strike 1
    # + nonce_reused with altered DP -> strike 2 + malformed share -> strike 3 (suspends key!) + trailing valid share (must not run!)
    copied = dict(valid[0], nonce="copiednonce1")
    reused_bad = dict(valid[1])
    # Alter DP to another valid DP or trigger bad_representation? Trigger nonce_reused by giving valid[2]'s DP/a/b with valid[1]'s nonce!
    reused_bad = dict(valid[2], nonce=valid[1]["nonce"])
    malformed = {"nonce": "bad1", "length": 1, "dp": ["0x1", "0x1"], "a": "0x1", "b": "0x1", "checkpoints": []}

    batch = [
        valid[0],       # 0: accepted
        valid[0],       # 1: duplicate (intra-batch!)
        valid[1],       # 2: accepted
        copied,         # 3: rejected (copied_dp, strike 1)
        reused_bad,     # 4: rejected (nonce_reused, strike 2)
        malformed,      # 5: rejected (not_on_curve, strike 3 -> suspends key!)
        valid[2],       # 6: must NOT be processed because key suspended at share 5!
    ]
    resp = c.post("/v1/shares", headers=h, json={"job_id": job["job_id"], "shares": batch})
    assert resp.status_code == 200
    body = resp.json()
    results = body["results"]
    assert len(results) == 6
    assert body["detail"] == "batch stopped: key is no longer active"
    assert [r["status"] for r in results] == [
        "accepted", "duplicate", "accepted", "rejected", "rejected", "rejected",
    ]
    assert results[3]["code"] == "copied_dp"
    assert results[4]["code"] == "nonce_reused"
    assert results[5]["code"] == "not_on_curve"

    stats = c.get(f"/admin/keys/{key_id}", headers=admin_headers()).json()
    assert stats["status"] == "suspended"
    assert stats["accepted_shares"] == 2
    assert stats["strikes"] == 3
