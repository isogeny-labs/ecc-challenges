"""Equivalence, boundary, and adversarial rejection tests for the native Rust
accelerator (`rust/ecc_accel`) and optimized Python fallback paths."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
import hashlib
import os
from pathlib import Path
import random
import shutil
from uuid import UUID

import pytest

from ecc_challenges.catalog import CHALLENGES
from ecc_challenges.multicurve import _rust_accel
from ecc_challenges.multicurve.codec import (
    MAX_TRAIL_STEPS,
    PREFIX,
    WALK_NEGATION,
    WALK_V2,
    WALK_V3,
    WALK_V4,
    WALK_V5,
    Namespace,
    Record,
    canonical,
    namespace,
)
from ecc_challenges.multicurve.curves import Instance, binary_inverse, binary_multiply, polynomial_remainder
from ecc_challenges.multicurve.instances import all_instances
from ecc_challenges.multicurve.pointindex import MAX_SEQ, locator, part_of, split_locator
from toy_curves import load_toy_instances

TEST_RUN = UUID("04e5b6c1-eafc-4c08-8cb6-0eb1e9c647f9")


@contextmanager
def python_fallback_only(monkeypatch):
    monkeypatch.setenv("ECC_ACCEL_DISABLE", "1")
    yield
    monkeypatch.delenv("ECC_ACCEL_DISABLE", raising=False)


def naive_affine_mul(inst: Instance, scalar: int, point):
    if point is None or scalar == 0:
        return None
    if scalar < 0:
        scalar, point = -scalar, inst.neg(point)
    result = None
    cur = point
    while scalar:
        if scalar & 1:
            result = inst._add(result, cur)
        scalar >>= 1
        if scalar:
            cur = inst._add(cur, cur)
    return result


def make_dp_record(ns: Namespace, trail_id: int, run_id: UUID = TEST_RUN) -> Record:
    st = ns.start(run_id, trail_id)
    pt, a, b = st.point, st.a, st.b
    table = ns.table()
    n = ns.instance.n
    for steps in range(1, 2000):
        if ns.walk_version == WALK_V4 and not ns.canonical_sign(pt):
            pt = ns.instance.neg(pt)
            a, b = (-a) % n, (-b) % n
        elif ns.walk_version == WALK_V5:
            pt, neg = ns.canonical_point(pt)
            if neg:
                a, b = (-a) % n, (-b) % n
        if ns.distinguished(pt):
            return Record(trail_id, steps, pt, a, b)
        delta, da, db = table[ns.partition(pt)]
        pt = ns.instance.add(pt, delta)
        a, b = (a + da) % n, (b + db) % n
    raise AssertionError(f"DP1 control did not terminate for {ns.campaign}")


def test_rust_library_is_loaded():
    if os.environ.get("ECC_ACCEL_DISABLE") == "1" or shutil.which("cargo") is None:
        pytest.skip("Rust accelerator disabled or cargo unavailable")
    # _rust_accel builds the crate beside the package it was imported from, so
    # an ordinary `pip install .` puts the package in site-packages with no
    # rust/ next to it and the accelerator can never load. That is a missing
    # precondition, not a defect in the accelerator: say so instead of failing
    # every run that installs the project rather than working in the checkout.
    crate = Path(_rust_accel.__file__).resolve().parents[3] / "rust" / "ecc_accel" / "Cargo.toml"
    if not crate.is_file() and not os.environ.get("ECC_ACCEL_LIB"):
        pytest.skip(f"no crate beside the imported package ({crate}); install with "
                    "pip install -e or set ECC_ACCEL_LIB to exercise the native path")
    assert _rust_accel.get_lib() is not None


@pytest.mark.parametrize("campaign", [c.id for c in CHALLENGES])
def test_all24_curves_rust_vs_python_fallback_and_exceptional_branches(campaign, monkeypatch):
    inst = next(c for c in all_instances() if c.id == campaign)
    if _rust_accel.get_lib() is not None:
        assert inst._rust_handle >= 0

    rng = random.Random(hashlib.sha256(campaign.encode()).digest())
    a1, b1 = rng.randrange(1, inst.n), rng.randrange(1, inst.n)
    a2, b2 = rng.randrange(1, inst.n), rng.randrange(1, inst.n)

    edge_pairs = [
        (0, 0),
        (1, 0),
        (0, 1),
        (2, 0),
        (0, 2),
        (1, 1),
        (inst.n - 1, 0),
        (0, inst.n - 1),
        (inst.n, 0),
        (0, inst.n),
        (inst.n + 5, inst.n + 9),
        (a1, b1),
        (a2, b2),
    ]
    for a, b in edge_pairs:
        rust_pt = inst.mul2(a, b)
        with python_fallback_only(monkeypatch):
            py_pt = inst.mul2(a, b)
        assert rust_pt == py_pt
        if rust_pt is not None:
            assert inst.mul2_equals(a, b, rust_pt)
            wrong = (rust_pt[0], (rust_pt[1] + 1) % inst.modulus) if inst.field_kind == "prime" else (rust_pt[0], rust_pt[1] ^ 1)
            assert not inst.mul2_equals(a, b, wrong)
            with python_fallback_only(monkeypatch):
                assert inst.mul2_equals(a, b, py_pt)
                assert not inst.mul2_equals(a, b, wrong)

    # Spot-check against naive affine reference on random coefficients + exceptional group laws
    ref_pt = inst._add(naive_affine_mul(inst, a1, inst.G), naive_affine_mul(inst, b1, inst.Q))
    assert inst.mul2(a1, b1) == ref_pt

    # Arbitrary non-G/Q point multiplication, negative scalars, P + (-P) == O, 2P
    arb = inst.mul2(3, 5)
    assert arb is not None
    assert inst.mul(13, arb) == naive_affine_mul(inst, 13, arb)
    assert inst.mul(-7, arb) == naive_affine_mul(inst, -7, arb)
    with python_fallback_only(monkeypatch):
        assert inst.mul(13, arb) == naive_affine_mul(inst, 13, arb)
        assert inst.mul(-7, arb) == naive_affine_mul(inst, -7, arb)


def test_two_torsion_and_binary_field_polynomial_identities(monkeypatch):
    # Prime curve with explicit 2-torsion point (0, 0): y^2 = x^3 + x mod 7 (order 8, G of order 4? use n=2 subgroup)
    prime_2t = Instance("toy-p2t", "prime", 3, 7, 1, 0, 2, 4, (0, 0), (0, 0))
    assert prime_2t.on_curve((0, 0))
    assert prime_2t.mul(2, (0, 0)) is None
    assert prime_2t.mul2(1, 1) is None
    with python_fallback_only(monkeypatch):
        assert prime_2t.mul(2, (0, 0)) is None
        assert prime_2t.mul2(1, 1) is None

    # Binary curve with explicit 2-torsion point (0, sqrt(b)): y^2 + xy = x^3 + 1 over GF(2^3) = x^3 + x + 1 (0b1011 = 11)
    bin_2t = Instance("toy-b2t", "binary", 3, 0b1011, 0, 1, 2, 3, (0, 1), (0, 1))
    assert bin_2t.on_curve((0, 1))
    assert bin_2t.mul(2, (0, 1)) is None
    assert bin_2t.mul2(1, 1) is None
    with python_fallback_only(monkeypatch):
        assert bin_2t.mul(2, (0, 1)) is None
        assert bin_2t.mul2(1, 1) is None

    # Check GF(2^m) fast multiply & inverse against schoolbook carryless reference across random elements
    rng = random.Random(20261227)
    for cid in ("ecc2-79", "ecc2-131", "ecc2-353"):
        inst = next(c for c in all_instances() if c.id == cid)
        for _ in range(25):
            u = rng.randrange(1, 1 << inst.bits)
            v = rng.randrange(1, 1 << inst.bits)
            prod = binary_multiply(u, v, inst.modulus)
            inv_u = binary_inverse(u, inst.modulus)
            assert binary_multiply(u, inv_u, inst.modulus) == 1
            # Distributive check: u*(v ^ 1) == (u*v) ^ u
            assert binary_multiply(u, v ^ 1, inst.modulus) == (prod ^ u)
            assert polynomial_remainder(prod, inst.modulus) == prod


@pytest.mark.parametrize(
    ("campaign", "walk"),
    [
        ("eccp-79", WALK_V2),
        ("eccp-79", WALK_NEGATION),
        ("ecc2k-130", WALK_V2),
        ("ecc2-131", WALK_V3),
        ("ecc2-131", WALK_V4),
        ("eccp-131", WALK_V4),
        ("ecc2-131", WALK_NEGATION),
    ],
)
def test_v2_batch_decode_and_verify_accepts_valid_and_rejects_every_bad_case(campaign, walk, monkeypatch):
    ns = Namespace(campaign, dp_bits=1, walk_version=walk)
    r0 = make_dp_record(ns, 1)
    r1 = make_dp_record(ns, 2)
    valid_batch = ns.encode(r0) + ns.encode(r1) + ns.encode(r0)

    # Valid decode + batch verify in both Rust (when available) and Python fallback
    decoded_rust = ns.decode(valid_batch)
    if _rust_accel.get_lib() is not None:
        handled, _, err = _rust_accel.verify_v2_batch_range(
            ns.instance._rust_handle, ns.walk_version, ns.dp_bits, ns.dp_shift,
            ns.field_bytes, ns.scalar_bytes, ns._id_bytes, TEST_RUN.bytes,
            valid_batch, 0, len(decoded_rust),
        )
        assert handled and err is None
    with python_fallback_only(monkeypatch):
        decoded_py = ns.decode(valid_batch)
        for rec in decoded_py:
            ns.verify(rec)
            ns.check_trail(rec, TEST_RUN)
    assert decoded_rust == decoded_py

    fb, sb = ns.field_bytes, ns.scalar_bytes

    def pack_raw(trail: int, steps: int, x: int, y: int, a: int, b: int) -> bytes:
        return (
            PREFIX.pack(trail, steps)
            + x.to_bytes(fb, "big")
            + y.to_bytes(fb, "big")
            + a.to_bytes(sb, "big")
            + b.to_bytes(sb, "big")
        )

    # Construct non-DP point on curve
    pt = ns.instance.G
    coeff_a = 1
    while ns.distinguished(pt):
        pt = ns.instance.add(pt, ns.instance.G)
        coeff_a += 1
    if ns.walk_version == WALK_V4 and not ns.canonical_sign(pt):
        pt = ns.instance.neg(pt)
        coeff_a = (-coeff_a) % ns.instance.n
    elif ns.walk_version == WALK_V5:
        pt, neg = ns.canonical_point(pt)
        if neg:
            coeff_a = (-coeff_a) % ns.instance.n

    bad_decode_payloads = [
        b"",
        valid_batch[:-1],
        pack_raw(1, 0, r0.point[0], r0.point[1], r0.a, r0.b),
        pack_raw(1, MAX_TRAIL_STEPS + 1, r0.point[0], r0.point[1], r0.a, r0.b),
        pack_raw(1, 1, ns._coord_limit, r0.point[1], r0.a, r0.b),
        pack_raw(1, 1, r0.point[0], ns._coord_limit, r0.a, r0.b),
        pack_raw(1, 1, r0.point[0], r0.point[1], ns.instance.n, r0.b),
        pack_raw(1, 1, r0.point[0], r0.point[1], r0.a, ns.instance.n),
        pack_raw(1, 1, pt[0], pt[1], coeff_a, 0),
    ]
    if ns.walk_version in (WALK_V4, WALK_V5):
        flipped_pt = ns.instance.neg(r0.point)
        if flipped_pt != r0.point:
            # For V5, selector canonicalizes first so DP predicate still holds and representative check rejects;
            # for V4, x is unchanged so DP predicate still holds and sign check rejects.
            bad_decode_payloads.append(pack_raw(r0.trail_id, r0.steps, flipped_pt[0], flipped_pt[1], r0.a, r0.b))

    for payload in bad_decode_payloads:
        with pytest.raises(ValueError) as rust_exc:
            ns.decode(payload)
        with python_fallback_only(monkeypatch):
            with pytest.raises(ValueError) as py_exc:
                ns.decode(payload)
        assert str(rust_exc.value) == str(py_exc.value)

    # Phase 2 rejections: (a) wrong witness a+1, (b) valid aG+bQ witness from wrong trail ID
    forged_a = pack_raw(r0.trail_id, r0.steps, r0.point[0], r0.point[1], (r0.a + 1) % ns.instance.n, r0.b)
    wrong_trail = pack_raw(r0.trail_id + 999, r0.steps, r0.point[0], r0.point[1], r0.a, r0.b)
    for bad_batch, expected_idx, expected_sub in [
        (ns.encode(r0) + forged_a, 1, "point does not equal aG+bQ"),
        (ns.encode(r0) + wrong_trail, 1, "DP b does not match its trail start"),
    ]:
        recs = ns.decode(bad_batch)
        assert len(recs) == 2
        if _rust_accel.get_lib() is not None:
            handled, fail_idx, err_msg = _rust_accel.verify_v2_batch_range(
                ns.instance._rust_handle, ns.walk_version, ns.dp_bits, ns.dp_shift,
                ns.field_bytes, ns.scalar_bytes, ns._id_bytes, TEST_RUN.bytes,
                bad_batch, 0, 2,
            )
            assert handled and fail_idx == expected_idx and err_msg == expected_sub
        with python_fallback_only(monkeypatch):
            with pytest.raises(ValueError) as py_exc:
                ns.verify(recs[expected_idx])
                ns.check_trail(recs[expected_idx], TEST_RUN)
            assert str(py_exc.value) == expected_sub


def test_pointindex_rust_and_python_fallback_parity():
    ns = namespace("eccp-79", 1)
    r0 = make_dp_record(ns, 1)
    r1 = make_dp_record(ns, 2)
    r0_dup = replace(r0, trail_id=77, steps=r0.steps + 5)
    raw = ns.encode(r0) + ns.encode(r1) + ns.encode(r0_dup)

    from ecc_challenges.multicurve.pointindex import Merger
    for seq in (1, 42, MAX_SEQ):
        py_entries = Merger._entries_from_raw(ns, raw, seq, 3)
        assert len(py_entries) == 2
        assert split_locator(py_entries[0]) == (seq, 0)
        assert split_locator(py_entries[1]) == (seq, 1)
        assert py_entries[0][8:] == locator(seq, 0)
        if _rust_accel.get_lib() is not None:
            packed = _rust_accel.pointindex_entries_with_parts(raw, ns.record_bytes, ns.field_bytes, seq)
            assert packed is not None
            entries_bytes, part_ids = packed
            rust_entries = [entries_bytes[i:i + 16] for i in range(0, len(entries_bytes), 16)]
            assert rust_entries == py_entries
            for entry, pid in zip(rust_entries, part_ids):
                assert part_of(entry) == f"{pid:03x}"


def test_catalog_and_instance_public_mutation_isolation():
    for ch in CHALLENGES:
        d1 = ch.public(False)
        d1["name"] = "MUTATED"
        assert ch.public(False)["name"] == ch.name
        d2 = ch.public(True)
        d2["protocols"].append(99)
        assert ch.public(True)["protocols"] != d2["protocols"]
    inst = next(c for c in all_instances() if c.id == "eccp-131")
    pub = inst.public()
    pub["G"][0] = "0x0"
    assert inst.public()["G"][0] == hex(inst.G[0])
    ns = namespace("eccp-131")
    assert ns._public_canonical == canonical(ns.public())


def test_toy_curves_parity(monkeypatch):
    for toy_id, (inst, planted) in load_toy_instances().items():
        assert inst.mul(planted, inst.G) == inst.Q
        ns = Namespace(toy_id, dp_bits=1, walk_version=WALK_NEGATION, instance=inst)
        rec = make_dp_record(ns, 1)
        ns.verify(rec)
        with python_fallback_only(monkeypatch):
            ns.verify(rec)
