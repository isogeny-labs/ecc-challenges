"""The specialised 131-bit engine against the reference engine and Python.

Walk 2 is the published walk: the fast engine must reproduce the reference
engine (ECC_ENGINE_FAST=0) bit for bit. Walks 3 and 4 are new; their oracle is
tests/walk131_reference.py. Batch size, thread count, round chunking and a
long-lived session must never change an output.
"""
from __future__ import annotations

from pathlib import Path
import importlib.util
import shutil
import struct
import subprocess
import sys

import pytest

from ecc_challenges.multicurve.codec import (
    DEFAULT_WALKS, WALK_V2, WALK_V3, WALK_V4, Namespace, Record, canonical,
    namespace, namespace_for_id, pinned_namespace, superseded_namespaces,
)

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "ecc_generic_runtime", ROOT / "worker/generic/runtime.py")
runtime = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = runtime
SPEC.loader.exec_module(runtime)
sys.path.insert(0, str(ROOT / "tests"))
from walk131_reference import reference_negations, reference_round  # noqa: E402

# Namespace ids computed by origin/main (7f43c4d) before walk versions existed.
GOLDEN_V2_IDS = {'ecc2-131': '684a94e39489b40a4b99828ce331ca87a6fd781799b6d9a4feaef1398665b544', 'eccp-131': '1da43b4d6debab349c71187ecb8184e392a38d972ecf495fb05b0eb9d85da950', 'ecc2k-130': '5c6ced1c2c2015646d847cf06367e685c23b57b82075821196ecaef31840060c', 'eccp-79': '4f59c5763dec32ca6faccf6ad4ecc285122cd5367ab9a48c8b1f444df27e8b5a'}
# Walk-4 ids as this tree builds them. See test_v4_namespace_ids_are_pinned.
GOLDEN_V4_IDS = {'ecc2-131': '797afa5d6dfaf5051c5d7902954245bf2180149be9bf68f99ff69d3a98f114b3', 'eccp-131': 'cd3deb9e322bdf63a803a76fe4e305e88ad95b28cf485e82bfecff2fb5fdab54'}
RUN = "18c3053b-96df-4879-a49d-18a52b8fdf8b"
CURVES = ("ecc2-131", "eccp-131")


@pytest.fixture(scope="module")
def engine(tmp_path_factory):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.fail("a C++17 compiler is required")
    out = tmp_path_factory.mktemp("fast131") / "engine"
    flags = ["-std=c++17", "-O2", "-x", "c++"]
    subprocess.run([compiler, *flags, str(ROOT / "worker/generic/engine.cu"),
                    "-o", str(out)], check=True, capture_output=True, text=True,
                   timeout=900)
    subprocess.run([str(out), "--self-test"], check=True, capture_output=True,
                   timeout=300)
    return out


def starts(ns, count):
    return [runtime.NativeState(ns.start(RUN, i)) for i in range(count)]


def same(left, right):
    assert left.states == right.states
    assert left.distinguished == right.distinguished


@pytest.mark.parametrize("campaign", CURVES + ("eccp-79", "eccp-109"))
def test_walk2_fast_engine_matches_reference_engine(engine, campaign, monkeypatch):
    ns = Namespace(campaign, dp_bits=3, walk_version=WALK_V2)
    initial = starts(ns, 9)
    monkeypatch.setenv("ECC_ENGINE_FAST", "0")
    expected = runtime.run_round(engine, "cpu", ns, initial, 40, timeout=900)
    assert expected.receipt["engine"] == "reference"
    monkeypatch.delenv("ECC_ENGINE_FAST")
    got = runtime.run_round(engine, "cpu", ns, initial, 40, timeout=900)
    assert got.receipt["engine"] == "fast131"
    same(got, expected)
    assert any(not s.active for s in got.states)  # DPs were exercised


@pytest.mark.parametrize("walk", (WALK_V3, WALK_V4))
@pytest.mark.parametrize("campaign", CURVES)
def test_new_walks_match_python_reference(engine, campaign, walk):
    ns = Namespace(campaign, dp_bits=5, walk_version=walk)
    initial = starts(ns, 6)
    got = runtime.run_round(engine, "cpu", ns, initial, 150, timeout=900)
    assert list(got.states) == reference_round(ns, initial, 150)
    assert got.distinguished
    for record in got.distinguished:
        ns.verify(record)  # aG + bQ = point, DP predicate, canonical sign


@pytest.mark.parametrize("campaign", CURVES)
def test_negation_map_keeps_exact_coefficients(engine, campaign):
    """Every state, not just DPs, must satisfy P = aG + bQ after negations.

    A lane's b carries the sign of its whole trail, so it only moves on an odd
    number of negations: counting them (the engine keeps the parity alone) is
    what says the negation map was exercised. Reading the parity off b instead
    is a coin toss per lane -- the five ecc2-131 lanes here are negated 28 to
    36 times each and every count happens to be even.
    """
    ns = Namespace(campaign, dp_bits=40 - 1, walk_version=WALK_V4)
    initial = starts(ns, 5)
    res = runtime.run_round(engine, "cpu", ns, initial, 60, timeout=900)
    negations = reference_negations(ns, initial, 60)
    assert all(negations), f"a lane was never negated: {negations}"
    for before, after, count in zip(initial, res.states, negations):
        assert ns.instance.mul2(after.a, after.b) == after.point
        assert ns.canonical_sign(after.point)
        assert (after.b != before.b) is bool(count % 2), "b lost its trail sign"


@pytest.mark.parametrize("campaign", CURVES)
def test_output_independent_of_batch_threads_and_chunking(engine, campaign, monkeypatch):
    ns = Namespace(campaign, dp_bits=4, walk_version=WALK_V4)
    initial = starts(ns, 11)
    monkeypatch.setenv("ECC_F131_BATCH", "1")
    monkeypatch.setenv("OMP_NUM_THREADS", "1")
    single = runtime.run_round(engine, "cpu", ns, initial, 100, timeout=900)
    for batch, threads in (("5", "3"), ("64", "2"), ("32", "4")):
        monkeypatch.setenv("ECC_F131_BATCH", batch)
        monkeypatch.setenv("OMP_NUM_THREADS", threads)
        same(runtime.run_round(engine, "cpu", ns, initial, 100, timeout=900), single)
    # Splitting a round is exact for walks 2 and 3; for 4 only the cycle state
    # (reset per call) can differ, which the reference models, so compare it.
    half = runtime.run_round(engine, "cpu", ns, initial, 50, timeout=900)
    rest = runtime.run_round(engine, "cpu", ns, half.states, 50, timeout=900)
    assert list(rest.states) == reference_round(ns, half.states, 50)


@pytest.mark.parametrize("walk", (WALK_V2, WALK_V3, WALK_V4))
def test_long_lived_session_matches_one_shot_rounds(engine, walk):
    ns = Namespace("ecc2-131", dp_bits=4, walk_version=walk)
    state = starts(ns, 7)
    oneshot, resumed = list(state), list(state)
    with runtime.EngineSession(engine, "cpu", ns, len(state)) as session:
        for steps in (30, 45, 25):
            a = runtime.run_round(engine, "cpu", ns, oneshot, steps, timeout=900)
            b = runtime.run_round(engine, "cpu", ns, resumed, steps, timeout=900,
                                  session=session)
            same(a, b)
            oneshot, resumed = list(a.states), list(b.states)
            # restart finished lanes the way the client does
            oneshot = [s if s.active else runtime.NativeState(ns.start(RUN, 100 + i), 1)
                       for i, s in enumerate(oneshot)]
            resumed = list(oneshot)


def test_session_rejects_wrong_round_shape(engine):
    ns = Namespace("eccp-131", dp_bits=4)
    with runtime.EngineSession(engine, "cpu", ns, 3) as session:
        with pytest.raises(ValueError):
            runtime.run_round(engine, "cpu", ns, starts(ns, 2), 5, session=session)


def test_native_job_rejects_overflowing_dp_window(engine, tmp_path):
    ns = Namespace("eccp-131", dp_bits=4, walk_version=WALK_V4)
    job = bytearray(runtime.pack_job(ns, 1, 1))
    struct.pack_into("<I", job, runtime.JOB_BYTES + 12, 0xfffffffe)
    path = tmp_path / "job.bin"
    path.write_bytes(job)
    source = tmp_path / "input.bin"
    source.write_bytes(runtime.pack_state(ns.start(RUN, 0), 1))
    result = subprocess.run([str(engine), "--backend", "cpu", str(path), str(source),
                             str(tmp_path / "output.bin"), str(tmp_path / "dps.bin")],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "invalid DP bit window" in result.stderr
    assert not (tmp_path / "output.bin").exists()


def test_session_rejects_non_decimal_step_count(engine, tmp_path):
    ns = Namespace("eccp-131", dp_bits=4, walk_version=WALK_V4)
    job = tmp_path / "job.bin"
    job.write_bytes(runtime.pack_job(ns, 1, 1))
    source = tmp_path / "input.bin"
    source.write_bytes(runtime.pack_state(ns.start(RUN, 0), 1))
    request = "\t".join(("round", str(source), str(tmp_path / "output.bin"),
                          str(tmp_path / "dps.bin"), "1garbage"))
    result = subprocess.run([str(engine), "--serve", "cpu", str(job)],
                            input=request + "\n", capture_output=True, text=True, timeout=60)
    assert result.returncode != 0
    assert "steps must be decimal digits" in result.stderr
    assert not (tmp_path / "output.bin").exists()


def test_portable_multiplication_carry_cases(tmp_path):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.fail("a C++17 compiler is required")
    values = (0, 1, 2, 2**32 - 1, 2**32, 2**63 - 1, 2**63, 2**64 - 1)
    cases = "\n".join(
        "{%dULL, %dULL, %dULL, %dULL}," % (a, b, a * b % 2**64, a * b >> 64)
        for a in values for b in values)
    source = tmp_path / "mulw.cpp"
    source.write_text('#include "fast131.h"\nint main() {\n'
                      'using ecc::f131::u64; const u64 cases[][4] = {\n' + cases +
                      '\n}; for (const auto& c : cases) { u64 lo, hi; '
                      'ecc::f131::mulw(c[0], c[1], lo, hi); '
                      'if (lo != c[2] || hi != c[3]) return 1; } return 0; }\n')
    binary = tmp_path / "mulw"
    subprocess.run([compiler, "-std=c++17", "-O2", "-U__SIZEOF_INT128__",
                    "-DF131_SOFT_CLMUL", "-I", str(ROOT / "worker/generic"),
                    str(source), "-o", str(binary)], check=True, capture_output=True,
                   text=True, timeout=120)
    subprocess.run([str(binary)], check=True, timeout=60)


def test_metal_split_word_product_boundaries(tmp_path):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.fail("a C++17 compiler is required")
    values = (0, 1, 2, 2**16 - 1, 2**16, 2**16 + 1,
              2**31 - 1, 2**31, 2**32 - 2, 2**32 - 1)
    cases = "\n".join(
        "{%dU, %dU, %dU, %dU}," % (a, b, (a * b) % 2**32, (a * b) >> 32)
        for a in values for b in values)
    source = tmp_path / "mul32.cpp"
    source.write_text('#include "fast131.h"\nint main() {\n'
                      'using ecc::f131::u32; const u32 cases[][4] = {\n' + cases +
                      '\n}; for (const auto& c : cases) { u32 lo, hi; '
                      'ecc::f131::mulw(c[0], c[1], lo, hi); '
                      'if (lo != c[2] || hi != c[3]) return 1; } return 0; }\n')
    binary = tmp_path / "mul32"
    subprocess.run([compiler, "-std=c++17", "-O2", "-DF131_SOFT_MUL32",
                    "-I", str(ROOT / "worker/generic"), str(source), "-o", str(binary)],
                   check=True, capture_output=True, text=True, timeout=120)
    subprocess.run([str(binary)], check=True, timeout=60)


def test_prime_gpu_limb_carry_and_borrow_boundaries(tmp_path):
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.fail("a C++17 compiler is required")
    values = (0, 1, 2, 2**16 - 1, 2**16, 2**31 - 1,
              2**31, 2**32 - 2, 2**32 - 1)
    add_cases = "\n".join(
        "{%dU, %dU, %dU, %dU, %dU}," %
        (a, b, cin, (a + b + cin) % 2**32, (a + b + cin) >> 32)
        for a in values for b in values for cin in (0, 1))
    sub_cases = "\n".join(
        "{%dU, %dU, %dU, %dU, %dU}," %
        (a, b, bin, (a - b - bin) % 2**32, int(a < b + bin))
        for a in values for b in values for bin in (0, 1))
    source = tmp_path / "limb32.cpp"
    source.write_text(
        '#include "fast131.h"\nint main() {\n'
        'using ecc::f131::u32; const u32 adds[][5] = {\n' + add_cases +
        '\n}; for (const auto& c : adds) { u32 carry; '
        'u32 out = ecc::f131::addc(c[0], c[1], c[2], carry); '
        'if (out != c[3] || carry != c[4]) return 1; }\n'
        'const u32 subs[][5] = {\n' + sub_cases +
        '\n}; for (const auto& c : subs) { u32 borrow; '
        'u32 out = ecc::f131::subb(c[0], c[1], c[2], borrow); '
        'if (out != c[3] || borrow != c[4]) return 2; } return 0; }\n')
    binary = tmp_path / "limb32"
    subprocess.run([compiler, "-std=c++17", "-O2", "-DF131_SOFT_MUL32",
                    "-I", str(ROOT / "worker/generic"), str(source), "-o", str(binary)],
                   check=True, capture_output=True, text=True, timeout=120)
    subprocess.run([str(binary)], check=True, timeout=60)


def test_new_walks_are_refused_on_other_curves(engine):
    with pytest.raises(ValueError):
        Namespace("eccp-109", walk_version=WALK_V4)
    with pytest.raises(ValueError):
        Namespace("ecc2-131", walk_version=9)


def test_defaults_and_old_namespaces_stay_valid():
    for campaign in CURVES:
        assert namespace(campaign).walk_version == DEFAULT_WALKS[campaign] == WALK_V4
        old = namespace(campaign, walk_version=WALK_V2)
        new = namespace(campaign)
        assert old.id != new.id
        assert old.walk["id"] == "certicom-affine-radding32-v2"
        assert old.walk["native_job"] == "ECCJOB03"
        # A manifest pinned before walk versions keeps rebuilding to V2.
        assert pinned_namespace(campaign, old.public()).id == old.id
        assert pinned_namespace(campaign, new.public()).id == new.id
    assert namespace("ecc2k-130").walk_version == WALK_V2


def test_v4_namespace_ids_are_pinned():
    """Walk 4's descriptor is hashed into the namespace id, and the id seeds
    every trail start, so editing the descriptor mints a namespace that stored
    points and running workers are not on.

    If this fails the descriptor moved. Either that was unintended -- revert
    it -- or it was deliberate, and then the text it replaced belongs in
    `codec.SUPERSEDED_WALKS`, verbatim, before these ids are updated.
    """
    for campaign, identity in GOLDEN_V4_IDS.items():
        assert namespace(campaign).walk_version == WALK_V4
        assert namespace(campaign).id == identity, campaign


@pytest.mark.parametrize("campaign", CURVES)
def test_a_run_pinned_to_a_superseded_descriptor_keeps_its_namespace(campaign):
    """Correcting a descriptor must not strand the runs already on the old one.

    The gateway rebuilds a run's namespace from its campaign and walk and
    requires the result to match the manifest it stored (multicurve/service.py
    `_run`); a rebuild that lands on the corrected id answers 503 for the rest
    of that run's life, and its uploaded points no longer check out, because
    the id is what derives their trail starts.
    """
    current = namespace(campaign)
    older = superseded_namespaces(campaign)
    assert older, "no superseded revision: this test would prove nothing"
    for pinned in older:
        manifest = pinned.public()
        assert pinned.id != current.id, "a revision that changed no id"

        rebuilt = pinned_namespace(campaign, manifest)
        assert rebuilt.id == manifest["namespace_id"]
        # Exactly the gateway's check, which decides 503 or not. It reads the
        # manifest bytes cached at construction, so compare that field, not a
        # freshly rendered public(): they are the same only if every value
        # derived from the id was derived from the right one.
        assert rebuilt._public_canonical == canonical(manifest)
        assert canonical(rebuilt.public()) == canonical(manifest)
        assert rebuilt._public_canonical == canonical(manifest)
        # The worker's: a saved state directory names its namespace by id.
        assert namespace_for_id(campaign, pinned.id).id == pinned.id

        # A point uploaded under the old namespace still verifies there, and
        # does not verify against the corrected one: the starts really differ.
        start = pinned.start(RUN, 3)
        record = Record(3, 1, start.point, start.a, start.b)
        pinned.check_trail(record, RUN)
        with pytest.raises(ValueError):
            current.check_trail(record, RUN)


@pytest.mark.parametrize("campaign", CURVES)
def test_a_superseded_namespace_keeps_nothing_cached_from_the_current_one(campaign):
    """Every value cached from the id must come from this namespace's own id.

    The constructor derives the id and then caches from it: `_start_prefix`
    for trail starts and `_public_canonical` for the manifest the gateway
    compares. Nothing recomputes either, so a revision applied after that
    point leaves a superseded namespace deriving the *current* namespace's
    trail starts -- points a pinned run uploaded no longer match the starts
    they were checked against -- and answering the gateway with the current
    manifest, which is a 503 for the rest of that run's life. #115 created
    exactly that gap by hoisting both caches into __init__ while the revision
    was still applied afterwards.

    The test above would catch it through behaviour; this one states the
    invariant, so a cache added after the hash fails here and says why.
    """
    current = namespace(campaign)
    older = superseded_namespaces(campaign)
    assert older, "no superseded revision: this test would prove nothing"
    for pinned in older:
        assert pinned.id != current.id, "a revision that changed no id"
        # Trail starts come from this namespace's own id, not the current one.
        assert pinned._start_prefix == b"ecc-start-v2:" + bytes.fromhex(pinned.id)
        assert pinned._start_prefix != current._start_prefix
        # What service.py and pipeline.py actually compare a stored manifest to.
        assert pinned._public_canonical == canonical(pinned.public())
        assert pinned._public_canonical != current._public_canonical


def test_v2_namespace_ids_are_unchanged():
    """Golden ids from the repository before walk versions existed."""
    golden = GOLDEN_V2_IDS
    for campaign, identity in golden.items():
        assert namespace(campaign, walk_version=WALK_V2).id == identity, campaign


def test_v4_rejections():
    ns = Namespace("eccp-131", dp_bits=1, walk_version=WALK_V4)
    inst = ns.instance
    # Find a DP-like point of each sign by scanning multiples of G.
    found = {}
    k = 1
    while len(found) < 2 and k < 4000:
        p = inst.mul(k, inst.G)
        if ns.distinguished(p):
            found.setdefault(ns.canonical_sign(p), (k, p))
        k += 1
    assert len(found) == 2
    k, upper = found[False]
    with pytest.raises(ValueError, match="canonical"):
        ns.check_record(Record(1, 1, upper, k, 0))
    k, ok = found[True]
    ns.check_record(Record(1, 1, ok, k, 0))
    start = ns.start(RUN, 5)
    ns.check_trail(Record(5, 1, ok, 1, start.b), RUN)
    ns.check_trail(Record(5, 1, ok, 1, (inst.n - start.b) % inst.n), RUN)
    with pytest.raises(ValueError):
        ns.check_trail(Record(5, 1, ok, 1, (start.b + 1) % inst.n), RUN)
    v2 = Namespace("eccp-131", dp_bits=1, walk_version=WALK_V2)
    with pytest.raises(ValueError):
        v2.check_trail(Record(5, 1, ok, 1, (inst.n - start.b) % inst.n), RUN)
