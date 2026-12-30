"""ctypes bridge to the zero-dependency native Rust accelerator (`rust/ecc_accel`).

Auto-builds a content-addressed release shared library when `cargo` and the crate
sources are available (immediately removing intermediate build artifacts to keep
disk usage under 500 KB), and falls back cleanly to Python when unavailable or
when `ECC_ACCEL_DISABLE=1` is set.
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_char_p, c_int32, c_size_t, c_ssize_t, c_uint8, c_uint16, c_uint32, c_uint64
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

DECODE_ERRORS: dict[int, str] = {
    1: "invalid trail identity or step count",
    2: "noncanonical affine coordinate",
    3: "noncanonical subgroup coefficient",
    4: "point is not canonical on this curve",
    5: "point does not satisfy the namespace DP predicate",
    6: "point is not the canonical representative of its +/- class",
    7: "point is not the canonical class representative",
}

VERIFY_ERRORS: dict[int, str] = {
    **DECODE_ERRORS,
    8: "point is not on the assigned curve",
    9: "point does not equal aG+bQ",
    10: "DP b does not match its trail start",
}

_LOCK = threading.Lock()
_LIB: ctypes.CDLL | None = None
_LOADED = False


def _shared_ext() -> str:
    if sys.platform == "darwin":
        return ".dylib"
    if os.name == "nt":
        return ".dll"
    return ".so"


def _bind_signatures(lib: ctypes.CDLL) -> ctypes.CDLL:
    u8_p = c_char_p
    lib.ecc_register_curve.argtypes = [
        c_uint8, c_uint32,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
    ]
    lib.ecc_register_curve.restype = c_int32

    lib.ecc_curve_mul2.argtypes = [
        c_int32, u8_p, c_size_t, u8_p, c_size_t, c_size_t, ctypes.c_void_p,
    ]
    lib.ecc_curve_mul2.restype = c_int32

    lib.ecc_curve_mul2_equals.argtypes = [
        c_int32,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
    ]
    lib.ecc_curve_mul2_equals.restype = c_int32

    lib.ecc_curve_mul.argtypes = [
        c_int32,
        u8_p, c_size_t,
        u8_p, c_size_t,
        u8_p, c_size_t,
        c_size_t, ctypes.c_void_p,
    ]
    lib.ecc_curve_mul.restype = c_int32

    lib.ecc_decode_check_v2_batch.argtypes = [
        c_int32, c_uint32, c_uint32, c_uint32, c_uint32, c_uint32,
        u8_p, c_size_t, POINTER(c_size_t),
    ]
    lib.ecc_decode_check_v2_batch.restype = c_int32

    lib.ecc_verify_v2_batch_range.argtypes = [
        c_int32, c_uint32, c_uint32, c_uint32, c_uint32, c_uint32,
        u8_p, u8_p, c_uint8,
        u8_p, c_size_t, c_size_t, c_size_t, POINTER(c_size_t),
    ]
    lib.ecc_verify_v2_batch_range.restype = c_int32

    lib.ecc_pointindex_entries.argtypes = [
        u8_p, c_size_t, c_size_t, c_size_t, c_uint64,
        ctypes.c_void_p, POINTER(c_uint16),
    ]
    lib.ecc_pointindex_entries.restype = c_ssize_t

    lib.ecc_pool_replay_segment.argtypes = [
        c_int32, c_uint32, c_uint32,
        u8_p, c_size_t,
        u8_p, u8_p, c_size_t, c_uint8,
        ctypes.c_void_p, POINTER(c_size_t),
    ]
    lib.ecc_pool_replay_segment.restype = c_int32
    return lib


def _build_or_locate() -> Path | None:
    explicit = os.environ.get("ECC_ACCEL_LIB")
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None

    crate_dir = Path(__file__).resolve().parents[3] / "rust" / "ecc_accel"
    manifest = crate_dir / "Cargo.toml"
    lib_rs = crate_dir / "src" / "lib.rs"
    if not (manifest.is_file() and lib_rs.is_file()):
        return None

    h = hashlib.sha256()
    h.update(manifest.read_bytes())
    h.update(b"\x00")
    h.update(lib_rs.read_bytes())
    digest = h.hexdigest()[:16]

    ext = _shared_ext()
    cached = Path(tempfile.gettempdir()) / f"ecc_accel_{digest}{ext}"
    if cached.is_file():
        return cached

    cargo = shutil.which("cargo")
    if not cargo:
        return None

    tmp_target = Path(tempfile.mkdtemp(prefix="ecc_accel_build_"))
    try:
        env = {
            **os.environ,
            "CARGO_TARGET_DIR": str(tmp_target),
            "CARGO_PROFILE_RELEASE_DEBUG": "0",
            "CARGO_INCREMENTAL": "0",
        }
        proc = subprocess.run(
            [cargo, "build", "--release", "--quiet", "--manifest-path", str(manifest)],
            env=env,
            capture_output=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            return None
        prefix = "" if os.name == "nt" else "lib"
        built = tmp_target / "release" / f"{prefix}ecc_accel{ext}"
        if not built.is_file():
            return None
        staging = cached.with_name(f".{cached.name}.{os.getpid()}.tmp")
        shutil.copyfile(built, staging)
        os.chmod(staging, 0o755)
        os.replace(staging, cached)
        return cached
    except Exception:
        return None
    finally:
        shutil.rmtree(tmp_target, ignore_errors=True)


def get_lib() -> ctypes.CDLL | None:
    global _LIB, _LOADED
    if os.environ.get("ECC_ACCEL_DISABLE") == "1":
        return None
    if _LOADED:
        return _LIB
    with _LOCK:
        if not _LOADED:
            path = _build_or_locate()
            if path is not None:
                try:
                    _LIB = _bind_signatures(ctypes.CDLL(str(path)))
                except OSError:
                    _LIB = None
            _LOADED = True
    return _LIB


def _int_be(value: int) -> bytes:
    if value == 0:
        return b""
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def register_curve(
    field_kind: str,
    bits: int,
    modulus: int,
    a: int,
    b: int,
    n: int,
    G: tuple[int, int],
    Q: tuple[int, int],
) -> int:
    lib = get_lib()
    if lib is None or bits > 511 or n.bit_length() > 511:
        return -1
    kind = 0 if field_kind == "prime" else (1 if field_kind == "binary" else -1)
    if kind < 0:
        return -1
    mb, ab, bb, nb = _int_be(modulus), _int_be(a), _int_be(b), _int_be(n)
    gxb, gyb = _int_be(G[0]), _int_be(G[1])
    qxb, qyb = _int_be(Q[0]), _int_be(Q[1])
    return int(lib.ecc_register_curve(
        kind, bits,
        mb, len(mb),
        ab, len(ab),
        bb, len(bb),
        nb, len(nb),
        gxb, len(gxb),
        gyb, len(gyb),
        qxb, len(qxb),
        qyb, len(qyb),
    ))


def curve_mul2(handle: int, a: int, b: int, field_bytes: int) -> tuple[int, int] | None:
    lib = get_lib()
    if lib is None or handle < 0:
        raise RuntimeError("Rust curve handle unavailable")
    ab, bb = _int_be(a), _int_be(b)
    buf = ctypes.create_string_buffer(2 * field_bytes)
    rc = int(lib.ecc_curve_mul2(handle, ab, len(ab), bb, len(bb), field_bytes, buf))
    if rc < 0:
        raise RuntimeError("Rust mul2 failed")
    if rc == 0:
        return None
    raw = buf.raw
    return (
        int.from_bytes(raw[:field_bytes], "big"),
        int.from_bytes(raw[field_bytes:], "big"),
    )


def curve_mul2_equals(handle: int, a: int, b: int, target: tuple[int, int]) -> bool:
    lib = get_lib()
    if lib is None or handle < 0:
        raise RuntimeError("Rust curve handle unavailable")
    ab, bb = _int_be(a), _int_be(b)
    txb, tyb = _int_be(target[0]), _int_be(target[1])
    rc = int(lib.ecc_curve_mul2_equals(
        handle, ab, len(ab), bb, len(bb), txb, len(txb), tyb, len(tyb),
    ))
    if rc < 0:
        raise RuntimeError("Rust mul2_equals failed")
    return rc == 1


def curve_mul(handle: int, scalar: int, point: tuple[int, int], field_bytes: int) -> tuple[int, int] | None:
    lib = get_lib()
    if lib is None or handle < 0 or scalar.bit_length() > 511:
        raise RuntimeError("Rust curve mul unavailable")
    kb = _int_be(scalar)
    pxb, pyb = _int_be(point[0]), _int_be(point[1])
    buf = ctypes.create_string_buffer(2 * field_bytes)
    rc = int(lib.ecc_curve_mul(handle, kb, len(kb), pxb, len(pxb), pyb, len(pyb), field_bytes, buf))
    if rc < 0:
        raise RuntimeError("Rust mul failed")
    if rc == 0:
        return None
    raw = buf.raw
    return (
        int.from_bytes(raw[:field_bytes], "big"),
        int.from_bytes(raw[field_bytes:], "big"),
    )


def decode_check_v2_batch(
    handle: int,
    walk_version: int,
    dp_bits: int,
    dp_shift: int,
    field_bytes: int,
    scalar_bytes: int,
    data: bytes,
) -> bool:
    """Return True if Rust validated every record in `data`, False if caller should fall back.
    Raises ValueError with exact codec message if any record is noncanonical."""
    lib = get_lib()
    if lib is None or handle < 0:
        return False
    fail_idx = c_size_t(0)
    rc = int(lib.ecc_decode_check_v2_batch(
        handle, walk_version, dp_bits, dp_shift, field_bytes, scalar_bytes,
        data, len(data), byref(fail_idx),
    ))
    if rc == 0:
        return True
    msg = DECODE_ERRORS.get(rc)
    if msg is not None:
        raise ValueError(msg)
    return False


def verify_v2_batch_range(
    handle: int,
    walk_version: int,
    dp_bits: int,
    dp_shift: int,
    field_bytes: int,
    scalar_bytes: int,
    ns_id_bytes: bytes,
    run_uuid_bytes: bytes,
    data: bytes,
    start_index: int,
    end_index: int,
    *,
    check_trails: bool = True,
) -> tuple[bool, int, str | None]:
    """Return `(handled, fail_index, error_message)`.
    When `handled` is True and `error_message` is None, all records in `[start_index, end_index)` passed."""
    lib = get_lib()
    if lib is None or handle < 0 or len(ns_id_bytes) != 32 or len(run_uuid_bytes) != 16:
        return False, 0, None
    fail_idx = c_size_t(0)
    rc = int(lib.ecc_verify_v2_batch_range(
        handle, walk_version, dp_bits, dp_shift, field_bytes, scalar_bytes,
        ns_id_bytes, run_uuid_bytes, 1 if check_trails else 0,
        data, len(data), start_index, end_index, byref(fail_idx),
    ))
    if rc == 0:
        return True, 0, None
    if rc == 11:
        raise RuntimeError("unable to derive a finite trail start")
    msg = VERIFY_ERRORS.get(rc)
    if msg is not None:
        return True, int(fail_idx.value), msg
    return False, 0, None


def pointindex_entries_with_parts(
    raw: bytes,
    record_bytes: int,
    field_bytes: int,
    seq: int,
) -> tuple[bytes, list[int]] | None:
    """Return `(packed_16byte_entries, uint16_part_ids)` or None if Rust unavailable."""
    lib = get_lib()
    if lib is None or not raw:
        return None
    count = len(raw) // record_bytes
    entries_buf = ctypes.create_string_buffer(count * 16)
    parts_arr = (c_uint16 * count)()
    unique = int(lib.ecc_pointindex_entries(
        raw, len(raw), record_bytes, field_bytes, seq, entries_buf, parts_arr,
    ))
    if unique < 0:
        return None
    return entries_buf.raw[:unique * 16], parts_arr[:unique]
