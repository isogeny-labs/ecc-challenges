"""The live-drift job summary.

.github/workflows/live-drift.yml writes this into `$GITHUB_STEP_SUMMARY`, so it
is how a person reads the verdict without opening a raw log. It must never
crash and never be silent: either failure would leave the alarm unreadable,
which is the habit the workflow exists to break.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from summarise_live_drift import summarise  # noqa: E402

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "summarise_live_drift.py"


def receipt(**kw):
    base = {"format": "live-site-drift-v1", "origin": "https://ecc-challenges.com",
            "checked": 62, "behind": False, "drift": [], "unreachable": []}
    base.update(kw)
    return base


def test_in_sync_says_so_and_names_the_count():
    out = summarise(receipt(), "0")
    assert "in sync" in out
    assert "**62**" in out
    assert "serves every page" in out


def test_drift_is_headlined_and_each_path_listed():
    rows = [{"drift": "missing", "detail": "this commit serves /algorithms; "
                                           "the live origin answers 404"},
            {"drift": "redirect", "detail": "this commit redirects /pollard-rho "
                                            "to /algorithms; the live origin answers 200 directly"}]
    out = summarise(receipt(behind=True, drift=rows), "1")
    assert "BEHIND" in out
    assert "/algorithms" in out
    assert "/pollard-rho" in out
    assert "serves every page" not in out


def test_an_unreachable_origin_is_not_headlined_in_sync():
    """The regression this file caught while being written.

    Exercised against an origin that does not resolve, the first version of
    this summary printed "in sync" because `behind` is false -- a comparison
    that never happened, rendered as a clean one. `check_live_site` exits 2
    there, and the headline has to agree with the exit status.
    """
    out = summarise(receipt(unreachable=[{"path": "/", "error": "timed out"}]), "2")
    assert "could not check" in out
    assert "in sync" not in out
    assert "unreachable" in out
    assert "timed out" in out
    assert "serves every page" not in out


def test_drift_outranks_an_unreachable_path():
    """check_live_site returns 1, not 2, when both are present."""
    out = summarise(receipt(behind=True, drift=[{"drift": "missing", "detail": "d"}],
                            unreachable=[{"path": "/x", "error": "timed out"}]), "1")
    assert "BEHIND" in out
    assert "could not check" not in out


def test_a_missing_receipt_says_could_not_check_and_names_the_status():
    out = summarise(None, "2")
    assert "could not check" in out
    assert "`2`" in out
    assert "not a drift verdict" in out


def test_a_missing_receipt_with_no_status_still_renders():
    out = summarise(None, None)
    assert "could not check" in out
    assert "unrecorded status" in out


@pytest.mark.parametrize("body", ["", "not json at all", "[1, 2, 3]", "null"])
def test_an_unusable_receipt_file_exits_zero_and_is_not_silent(tmp_path, body):
    path = tmp_path / "receipt.json"
    path.write_text(body)
    done = subprocess.run([sys.executable, str(SCRIPT), str(path)],
                          capture_output=True, text=True, env={"STATUS": "2", "PATH": "/usr/bin"})
    assert done.returncode == 0, "the summary must never fail the job"
    assert "could not check" in done.stdout


def test_an_absent_receipt_file_exits_zero(tmp_path):
    done = subprocess.run([sys.executable, str(SCRIPT), str(tmp_path / "nope.json")],
                          capture_output=True, text=True, env={"PATH": "/usr/bin"})
    assert done.returncode == 0
    assert "could not check" in done.stdout


def test_a_real_receipt_round_trips_through_the_file(tmp_path):
    path = tmp_path / "receipt.json"
    path.write_text(json.dumps(receipt(behind=True,
                                       drift=[{"drift": "missing", "detail": "d"}])))
    done = subprocess.run([sys.executable, str(SCRIPT), str(path)],
                          capture_output=True, text=True, env={"STATUS": "1", "PATH": "/usr/bin"})
    assert done.returncode == 0
    assert "BEHIND" in done.stdout
