"""The one-line installers validate API keys the way the worker does.

A key the installer accepts must be a key the worker accepts, or the install
succeeds and the first start dies with ``contributor API key is invalid``.
The installers therefore carry a copy of the gateway's key format; these
tests run the copy in ``install.sh`` and keep every copy in step with the
server's ``KEY_PATTERN``.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess

import pytest

from ecc_challenges.security import KEY_PATTERN

REPO = Path(__file__).resolve().parents[1]
INSTALL_SH = REPO / "src/ecc_challenges/install/install.sh"
INSTALL_PS1 = REPO / "src/ecc_challenges/install/install.ps1"
CLIENT = REPO / "worker/client.py"

# The key wire format, without the server pattern's anchors and capture
# groups: ecc1_ + 24 lowercase hex + _ + 43 urlsafe characters.
CORE = "ecc1_[0-9a-f]{24}_[A-Za-z0-9_-]{43}"
HEX_ID = "ab" * 12            # 24 lowercase hex characters
SECRET = "Ab1" * 14 + "Z"     # 43 urlsafe characters
GOOD = f"ecc1_{HEX_ID}_{SECRET}"


def test_every_key_pattern_copy_matches_the_server():
    # If the server format changes, these copies must change with it, or a
    # key that saves passes the installer and dies in the worker.
    unanchored = KEY_PATTERN.pattern.strip("^$").replace("(", "").replace(")", "")
    assert CORE == unanchored
    for path in (INSTALL_SH, INSTALL_PS1, CLIENT):
        assert CORE in path.read_text(), f"{path.name} validates a different key format"


# The installer tests run sh with a trimmed environment so the test's own
# settings cannot leak into it. A python3 from a tool cache (setup-python on a
# CI runner) is a shared build, and without LD_LIBRARY_PATH its loader cannot
# find libpython: every subprocess then exits 127 and the installer reports
# python3 as missing. Carry that one variable through when it is set; it says
# where libpython is, not what the installer should do.
LOADER = {name: value for name, value in os.environ.items()
          if name == "LD_LIBRARY_PATH"}


def key_problem_script() -> str:
    text = INSTALL_SH.read_text()
    block = text.split("# KEY-CHECK-BEGIN", 1)[1].split("# KEY-CHECK-END", 1)[0]
    return block + '\nkey_problem "$1"\n'


def run_key_problem(value: str) -> subprocess.CompletedProcess:
    env = {"PYTHON": "python3", "PATH": os.environ["PATH"], **LOADER}
    return subprocess.run(["sh", "-c", key_problem_script(), "sh", value],
                          env=env, capture_output=True, text=True, timeout=60)


def test_a_well_formed_key_has_no_problem():
    proc = run_key_problem(GOOD)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def test_surrounding_whitespace_is_not_part_of_the_key():
    proc = run_key_problem(f"  {GOOD} \n")
    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize(("value", "expected"), [
    ("", "it is empty"),
    ("hello", "it does not start with ecc1_"),
    (f"ecc1_{HEX_ID}_" + "b" * 42, "72 characters"),    # truncated tail
    (f"ecc1_{HEX_ID}_" + "b" * 44, "74 characters"),    # extra tail
    ("ecc1_" + "AB" * 12 + "_" + SECRET, "wrong characters"),  # id not hex
    (f"ecc1_{HEX_ID}+" + SECRET, "wrong characters"),   # wrong separator
])
def test_the_defect_is_named(value, expected):
    proc = run_key_problem(value)
    assert proc.returncode == 1
    assert expected in proc.stdout, proc.stdout


def test_the_installer_uses_the_check():
    # The block is only useful while the install flow calls it.
    usage = INSTALL_SH.read_text().split("# KEY-CHECK-END", 1)[1]
    assert "key_problem" in usage
