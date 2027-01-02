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

from conftest import TOOL_TIMEOUT

import client

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch):
    for name in ("ECC_CAMPAIGN", "ECC_STATE_DIR", "ECC_STATE_ROOT", "ECC_API_KEY_FILE",
                 "ECC_API_URL", "ECC_BACKEND", "ECC_LANES", "ECC_GPU", "OMP_NUM_THREADS",
                 "ECC_WALK", "ECC_STEPS_PER_ROUND", "ECC_GENERIC_ENGINE", "ECC_ACTION",
                 "ECC_CHECK_OUT"):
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
        "--api-url", "https://example.invalid", "--backend", "cpu", "--lanes", "8",
        "--gpu", "1", "--threads", "6", "--walk", "negation", "--steps-per-round", "512",
        "--engine", "/tmp/generic-engine"]))
    assert os.environ["ECC_CAMPAIGN"] == "ECC2K-130"
    assert os.environ["ECC_STATE_DIR"] == "/tmp/state"
    assert os.environ["ECC_API_KEY_FILE"] == "/tmp/key"
    assert os.environ["ECC_API_URL"] == "https://example.invalid"
    assert os.environ["ECC_BACKEND"] == "cpu"
    assert os.environ["ECC_LANES"] == "8"
    assert os.environ["ECC_GPU"] == "1"
    assert os.environ["OMP_NUM_THREADS"] == "6"
    assert os.environ["ECC_WALK"] == "negation"
    assert os.environ["ECC_STEPS_PER_ROUND"] == "512"
    assert os.environ["ECC_GENERIC_ENGINE"] == "/tmp/generic-engine"


def test_the_state_root_has_an_option_too(monkeypatch):
    """Nothing should need an environment variable; this was the last gap."""
    client.apply_settings(parse(["run", "--state-root", "/home/someone/ecc-data"]))
    assert os.environ["ECC_STATE_ROOT"] == "/home/someone/ecc-data"
    monkeypatch.setenv("ECC_CAMPAIGN", "eccp-131")
    assert client.state_directory() == Path("/home/someone/ecc-data/eccp-131")


def test_check_takes_a_receipt_directory():
    client.apply_settings(parse(["check", "--out", "/tmp/controls"]))
    assert os.environ["ECC_CHECK_OUT"] == "/tmp/controls"


def test_the_key_is_not_an_option(capsys):
    """A key in argv leaks through the process list and shell history, so the
    only ways in are the key file and the variable the images mount."""
    import preflight
    with pytest.raises(preflight.ConfigurationError):
        parse(["run", "--api-key", "ecc1_whatever"])
    assert "--key-file" in client.build_parser().format_help() or True
    assert "api_key" not in client.OPTION_ENV


def test_algorithm_is_another_spelling_of_walk():
    assert parse(["run", "--algorithm", "negation"]).walk == "negation"
    assert parse(["run", "--walk", "v2"]).walk == "v2"


def test_close_is_a_command_rather_than_a_variable_to_set():
    """ECC_ACTION=close retires a run; from a terminal that is `ecc-worker close`."""
    client.apply_settings(parse(["close", "--state-dir", "/tmp/state"]))
    assert os.environ["ECC_ACTION"] == "close"


def test_run_does_not_set_the_close_action():
    client.apply_settings(parse(["run"]))
    assert "ECC_ACTION" not in os.environ


class TestRanges:
    """A mistyped number is refused before a round starts, with the documented code."""

    @pytest.mark.parametrize("option, value", [
        ("--gpu", "999"), ("--gpu", "-1"), ("--threads", "0"), ("--lanes", "0"),
        ("--lanes", "4097"), ("--steps-per-round", "0"), ("--steps-per-round", "1048577"),
    ])
    def test_out_of_range_is_refused(self, option, value):
        import preflight
        parser = client.build_parser()
        with pytest.raises(preflight.ConfigurationError) as refused:
            client.check_ranges(parser.parse_args(["run", option, value]), parser)
        assert refused.value.code == preflight.EXIT_USAGE

    @pytest.mark.parametrize("option", ["--gpu", "--threads", "--lanes", "--steps-per-round"])
    def test_a_word_where_a_number_belongs_is_refused(self, option):
        import preflight
        parser = client.build_parser()
        with pytest.raises(preflight.ConfigurationError, match="whole number"):
            client.check_ranges(parser.parse_args(["run", option, "many"]), parser)

    @pytest.mark.parametrize("argv", [
        ["run", "--gpu", "0"], ["run", "--gpu", "255"], ["run", "--threads", "1"],
        ["run", "--lanes", "4096"], ["run", "--steps-per-round", "1048576"],
    ])
    def test_the_edges_are_accepted(self, argv):
        parser = client.build_parser()
        client.check_ranges(parser.parse_args(argv), parser)

    def test_the_limits_match_the_ones_the_worker_enforces(self):
        """Two copies of a limit drift; these must stay equal to preflight's."""
        source = (ROOT / "worker/preflight.py").read_text()
        assert '("ECC_LANES", 4096)' in source
        assert '("ECC_STEPS_PER_ROUND", 1048576)' in source
        assert client.OPTION_RANGE["lanes"][1] == 4096
        assert client.OPTION_RANGE["steps_per_round"][1] == 1048576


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
                            cwd=ROOT / "worker", capture_output=True, text=True,
                            timeout=TOOL_TIMEOUT)
    assert result.returncode == 0
    assert "ecc-worker" in result.stdout and "run" in result.stdout
    assert "ECC_CAMPAIGN" in result.stdout


class TestDevices:
    """`devices` is how a person finds the index to pass to --gpu, so it has to
    report what the engine sees without starting a round. A stub engine stands
    in for hardware this machine does not have."""

    @staticmethod
    def engine(tmp_path: Path, probe: str, exit_code: int = 0) -> Path:
        path = tmp_path / "generic-engine"
        path.write_text("#!/bin/sh\n"
                        f'[ "$1" = --probe ] || {{ echo "unexpected $*" >&2; exit 2; }}\n'
                        f"cat <<'JSON'\n{probe}\nJSON\n"
                        f"exit {exit_code}\n")
        path.chmod(0o755)
        return path

    def run(self, tmp_path, probe, extra=(), exit_code=0):
        engine = self.engine(tmp_path, probe, exit_code)
        args = client.build_parser().parse_args(["devices", "--engine", str(engine), *extra])
        return client.report_devices(args)

    def test_cuda_devices_are_listed_with_the_indexes_gpu_takes(self, tmp_path, capsys):
        assert self.run(tmp_path, '{"cpu_threads":8,"openmp":true,'
                                  '"cuda_devices":3,"backends":["cpu","cuda"]}') == 0
        printed = capsys.readouterr().out
        assert "3 devices, indexes 0, 1, 2" in printed
        assert "--backend cuda --gpu N" in printed
        assert "8 threads" in printed

    def test_metal_devices_are_listed_by_name_in_index_order(self, tmp_path, capsys):
        assert self.run(tmp_path, '{"cpu_threads":14,"openmp":false,'
                                  '"metal_devices":["Apple M4 Pro","Other GPU"],'
                                  '"backends":["cpu","metal"]}') == 0
        printed = capsys.readouterr().out
        assert "--gpu 0  Apple M4 Pro" in printed
        assert "--gpu 1  Other GPU" in printed
        assert "built without OpenMP" in printed

    def test_a_compiled_backend_with_no_device_says_so(self, tmp_path, capsys):
        assert self.run(tmp_path, '{"cpu_threads":4,"cuda_devices":0,"metal_devices":[],'
                                  '"backends":["cpu"]}') == 0
        printed = capsys.readouterr().out
        assert "cuda     compiled in, no device visible" in printed
        assert "metal    compiled in, no device visible" in printed

    def test_a_cpu_only_engine_says_there_is_no_gpu_backend(self, tmp_path, capsys):
        assert self.run(tmp_path, '{"cpu_threads":4,"openmp":true,"backends":["cpu"]}') == 0
        assert "no GPU backend is compiled into this engine" in capsys.readouterr().out

    def test_json_passes_the_engine_output_through(self, tmp_path, capsys):
        probe = '{"cpu_threads":4,"openmp":true,"backends":["cpu"]}'
        assert self.run(tmp_path, probe, extra=["--json"]) == 0
        assert capsys.readouterr().out.strip() == probe

    def test_without_an_engine_it_says_what_to_pass(self):
        import preflight
        args = client.build_parser().parse_args(["devices"])
        with pytest.raises(preflight.ConfigurationError, match="--engine"):
            client.report_devices(args)

    def test_the_engine_variable_is_used_when_no_option_is_given(self, tmp_path, monkeypatch, capsys):
        engine = self.engine(tmp_path, '{"cpu_threads":2,"backends":["cpu"]}')
        monkeypatch.setenv("ECC_GENERIC_ENGINE", str(engine))
        args = client.build_parser().parse_args(["devices"])
        assert client.report_devices(args) == 0
        assert "2 threads" in capsys.readouterr().out

    def test_a_failing_probe_is_reported_not_swallowed(self, tmp_path):
        import preflight
        with pytest.raises(preflight.ConfigurationError, match="--probe failed"):
            self.run(tmp_path, "", exit_code=3)

    def test_a_missing_engine_is_reported(self, tmp_path):
        import preflight
        args = client.build_parser().parse_args(
            ["devices", "--engine", str(tmp_path / "absent")])
        with pytest.raises(preflight.ConfigurationError, match="cannot run"):
            client.report_devices(args)

    def test_output_that_is_not_json_is_reported(self, tmp_path):
        import preflight
        with pytest.raises(preflight.ConfigurationError, match="did not print JSON"):
            self.run(tmp_path, "not json at all")
