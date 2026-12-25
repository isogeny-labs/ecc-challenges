"""The worker's command line.

``ecc-worker run`` is the simple way to start a worker: every setting has an
option, and a native install needs none of them. The forms that predate this
CLI still work, because the container images run the client with no arguments
and CI runs it with ``--check``.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

import pytest

import client

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("ECC_CAMPAIGN", "ECC_STATE_DIR", "ECC_STATE_ROOT", "ECC_API_KEY_FILE",
                 "ECC_API_URL", "ECC_BACKEND", "ECC_LANES"):
        monkeypatch.delenv(name, raising=False)


def parse(argv):
    return client.build_parser().parse_args(client.normalise(argv))


@pytest.mark.parametrize("argv, command", [
    ([], "run"),                      # the container images' ENTRYPOINT
    (["--check"], "check"),           # CI and the image self-test
    (["--preflight"], "preflight"),
    (["run"], "run"),
    (["check"], "check"),
    (["preflight"], "preflight"),
])
def test_legacy_and_named_commands_reach_the_same_places(argv, command):
    assert parse(argv).command == command


def test_options_may_come_without_naming_run():
    assert parse(["--campaign", "eccp-131"]).command == "run"
    assert parse(["--campaign", "eccp-131"]).campaign == "eccp-131"


def test_every_option_sets_the_variable_the_worker_reads(monkeypatch):
    client.apply_settings(parse([
        "run", "--campaign", "ECC2K-130", "--state-dir", "/tmp/state", "--key-file", "/tmp/key",
        "--api-url", "https://example.invalid", "--backend", "cpu", "--lanes", "8"]))
    assert os.environ["ECC_CAMPAIGN"] == "ECC2K-130"
    assert os.environ["ECC_STATE_DIR"] == "/tmp/state"
    assert os.environ["ECC_API_KEY_FILE"] == "/tmp/key"
    assert os.environ["ECC_API_URL"] == "https://example.invalid"
    assert os.environ["ECC_BACKEND"] == "cpu"
    assert os.environ["ECC_LANES"] == "8"


def test_an_absent_option_leaves_the_variable_alone(monkeypatch):
    monkeypatch.setenv("ECC_CAMPAIGN", "eccp-97")
    client.apply_settings(parse(["run"]))
    assert os.environ["ECC_CAMPAIGN"] == "eccp-97"


def test_an_option_wins_over_the_variable(monkeypatch):
    monkeypatch.setenv("ECC_CAMPAIGN", "eccp-97")
    client.apply_settings(parse(["run", "--campaign", "eccp-131"]))
    assert os.environ["ECC_CAMPAIGN"] == "eccp-131"


def test_a_rejected_option_uses_the_documented_configuration_exit_code():
    """Exit codes are a published contract, so argparse's own 2 must not leak."""
    import preflight
    with pytest.raises(preflight.ConfigurationError) as refused:
        parse(["run", "--backend", "quantum"])
    assert refused.value.code == preflight.EXIT_USAGE

    with pytest.raises(preflight.ConfigurationError):
        parse(["--wat"])


class TestStateDirectory:
    """Containers keep /data; a native install gets one directory per challenge."""

    def test_container_default(self):
        assert client.state_directory() == Path("/data")

    def test_explicit_directory_wins(self, monkeypatch):
        monkeypatch.setenv("ECC_STATE_ROOT", "/home/someone/ecc-data")
        monkeypatch.setenv("ECC_STATE_DIR", "/mnt/run")
        assert client.state_directory() == Path("/mnt/run")

    def test_native_root_is_split_by_challenge(self, monkeypatch):
        monkeypatch.setenv("ECC_STATE_ROOT", "/home/someone/ecc-data")
        monkeypatch.setenv("ECC_CAMPAIGN", "ECC2K-130")
        assert client.state_directory() == Path("/home/someone/ecc-data/ecc2k-130")

    def test_native_root_without_a_challenge_uses_the_new_run_default(self, monkeypatch):
        monkeypatch.setenv("ECC_STATE_ROOT", "/home/someone/ecc-data")
        assert client.state_directory() == Path("/home/someone/ecc-data") / client.NEW_RUN_CAMPAIGN

    def test_preflight_resolves_the_same_directory(self, monkeypatch):
        """Two defaults would drift; preflight must report the directory run uses."""
        import preflight
        monkeypatch.setenv("ECC_STATE_ROOT", "/home/someone/ecc-data")
        monkeypatch.setenv("ECC_CAMPAIGN", "eccp-131")
        seen = {}

        def record(root, protocol):
            seen["root"] = root
            raise preflight.StateUnusable("stop here", preflight.EXIT_STATE_UNUSABLE)

        monkeypatch.setattr(preflight, "check_state", record)
        monkeypatch.setattr(preflight, "check_generic_configuration", lambda: None)
        with pytest.raises(preflight.StateUnusable):
            preflight.preflight()
        assert seen["root"] == client.state_directory()


def test_help_names_the_run_command():
    """A person who types the bare command should be told what to run."""
    result = subprocess.run([sys.executable, "-B", "client.py", "--help"],
                            cwd=ROOT / "worker", capture_output=True, text=True, timeout=60)
    assert result.returncode == 0
    assert "ecc-worker" in result.stdout and "run" in result.stdout
    assert "ECC_CAMPAIGN" in result.stdout
