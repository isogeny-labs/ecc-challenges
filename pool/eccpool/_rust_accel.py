"""ctypes bridge from `eccpool` to the zero-dependency native Rust accelerator (`rust/ecc_accel`).

Shares the same content-addressed shared library cache as `ecc_challenges.multicurve._rust_accel`,
auto-building when `cargo` and `rust/ecc_accel` are available and falling back cleanly to Python
when unavailable or when `ECC_ACCEL_DISABLE=1` is set.
"""
from __future__ import annotations

import ctypes
from ctypes import POINTER, byref, c_char_p, c_int32, c_size_t, c_uint8, c_uint32
import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading

_LOCK = threading.Lock()
_LIB: ctypes.CDLL | None = None
_LOADED = False


def _shared_ext() -> str:
    if sys.platform == "darwin":
        return ".dylib"
    if os.name == "nt":
        return ".dll"
    return ".so"


def _bind(lib: ctypes.CDLL) -> ctypes.CDLL:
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

    lib.ecc_pool_replay_segment.argtypes = [
        c_int32, c_uint32, c_uint32,
        u8_p, c_size_t,
        u8_p, u8_p, c_size_t, c_uint8,
        ctypes.c_void_p, POINTER(c_size_t),
    ]
    lib.ecc_pool_replay_segment.restype = c_int32
    return lib


def _locate_or_build() -> Path | None:
    explicit = os.environ.get("ECC_ACCEL_LIB")
    if explicit:
        path = Path(explicit)
        return path if path.is_file() else None

    crate_dir = Path(__file__).resolve().parents[2] / "rust" / "ecc_accel"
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
            path = _locate_or_build()
            if path is not None:
                try:
                    _LIB = _bind(ctypes.CDLL(str(path)))
                except OSError:
                    _LIB = None
            _LOADED = True
    return _LIB


def _int_be(value: int) -> bytes:
    if value == 0:
        return b""
    return value.to_bytes((value.bit_length() + 7) // 8, "big")


def register_prime_curve(
    p: int, a: int, b: int, n: int, G: tuple[int, int], Q: tuple[int, int],
) -> int:
    lib = get_lib()
    bits = p.bit_length()
    if lib is None or bits > 511 or n.bit_length() > 511:
        return -1
    pb, ab, bb, nb = _int_be(p), _int_be(a), _int_be(b), _int_be(n)
    gxb, gyb = _int_be(G[0]), _int_be(G[1])
    qxb, qyb = _int_be(Q[0]), _int_be(Q[1])
    return int(lib.ecc_register_curve(
        0, bits,
        pb, len(pb),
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


def curve_mul(handle: int, k: int, point: tuple[int, int], field_bytes: int) -> tuple[int, int] | None:
    lib = get_lib()
    if lib is None or handle < 0 or k.bit_length() > 511:
        raise RuntimeError("Rust curve mul unavailable")
    kb = _int_be(k)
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


def replay_segment(
    handle: int,
    dp_bits: int,
    r: int,
    mults_packed: bytes,
    field_bytes: int,
    P: tuple[int, int],
    steps: int,
    expect_dp_at_end: bool,
) -> tuple[bool, tuple[int, int] | None, str | None]:
    """Return `(handled, end_point, err_or_none)`."""
    lib = get_lib()
    if lib is None or handle < 0 or steps < 0:
        return False, None, None
    pxb = P[0].to_bytes(field_bytes, "big")
    pyb = P[1].to_bytes(field_bytes, "big")
    out_buf = ctypes.create_string_buffer(2 * field_bytes)
    early_step = c_size_t(0)
    rc = int(lib.ecc_pool_replay_segment(
        handle, dp_bits, r,
        mults_packed, field_bytes,
        pxb, pyb, steps, 1 if expect_dp_at_end else 0,
        out_buf, byref(early_step),
    ))
    if rc < 0:
        return False, None, None
    if rc == 1:
        return True, None, "walk hit the point at infinity"
    raw = out_buf.raw
    pt = (
        int.from_bytes(raw[:field_bytes], "big"),
        int.from_bytes(raw[field_bytes:], "big"),
    )
    if rc == 2:
        return True, pt, f"distinguished point reached early (step {int(early_step.value)} of {steps})"
    if rc == 3:
        return True, pt, "segment end is not distinguished"
    return True, pt, None
