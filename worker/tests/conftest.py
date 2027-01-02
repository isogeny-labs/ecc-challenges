"""Worker tests that run on every supported OS and architecture.

They need only Python, pytest and a built engine: no PostgreSQL, AWS mocks or
service dependencies, so the same suite runs on Linux, macOS and Windows,
x86-64 and arm64. Set ECC_TEST_ENGINE to test a prebuilt engine (a CMake or
installer build, or a Metal build); otherwise one is compiled with g++/clang++.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
# Both ahead of site-packages: these tests must exercise the tree they live in.
# `src` was appended, so an `ecc_challenges` installed in the interpreter won
# instead -- on wrx90-10 (2026-12-31) a copy an earlier job had left in the
# runner's Python tool cache shadowed the repository, and the suite failed to
# collect with `cannot import name 'namespace_for_id'` against a module nobody
# had edited. A developer with `pip install -e .` never sees it, because there
# the installed copy is the repository.
for _path in (ROOT / "src", ROOT / "worker"):
    sys.path.insert(0, str(_path))


# How long an external tool -- a compiler, CMake, the engine itself -- may run
# before the test treats it as hung. A deadlock detector, not a performance
# budget: every one of these finishes in seconds on an idle machine (the CMake
# compile guarded below: 1.8 s), and the values were calibrated for one. On
# wrx90-10, 2027-01-02, that compile exceeded 120 s and this suite took 974 s
# against about 35 s on an idle box. Raising the floor keeps the detector and
# stops a slow runner reporting a failure that is not one; the calling job's
# own `timeout-minutes` still bounds the worst case.
TOOL_TIMEOUT = float(os.environ.get("ECC_TEST_TOOL_TIMEOUT") or 600)


@pytest.fixture(scope="session")
def engine(tmp_path_factory) -> Path:
    supplied = os.environ.get("ECC_TEST_ENGINE")
    if supplied:
        return Path(supplied)
    compiler = shutil.which("g++") or shutil.which("clang++")
    if compiler is None:
        pytest.fail("set ECC_TEST_ENGINE or install a C++17 compiler")
    executable = tmp_path_factory.mktemp("engine") / "generic-engine"
    subprocess.run(
        [compiler, "-std=c++17", "-O2", "-x", "c++",
         str(ROOT / "worker/generic/engine.cu"), "-o", str(executable)],
        check=True, capture_output=True, text=True, timeout=TOOL_TIMEOUT,
    )
    return executable


@pytest.fixture(scope="session")
def probe(engine) -> dict:
    result = subprocess.run([str(engine), "--probe"], check=True,
                            capture_output=True, text=True, timeout=TOOL_TIMEOUT)
    return json.loads(result.stdout)
