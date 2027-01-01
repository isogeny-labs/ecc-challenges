"""The one-line installer handles the API key end to end.

install.sh is run for real in a sandbox: a fake ``curl`` on PATH serves a
tarball whose ``deploy/native/install.sh`` is a stub that installs a stub
worker, and answers the campaigns probe. HOME points at a temporary
directory, so the key file and state directory land there.
"""

from __future__ import annotations

import os
import pty
import re
import select
import signal
import stat
import subprocess
import sys
import tarfile
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "src/ecc_challenges/install/install.sh"
KEY = "ecc1_" + "0123456789abcdef01234567" + "_" + "A" * 43
# Mirrors the wrapper deploy/native/install.sh writes, including the defaults a
# native install relies on, and the 'run' command the installer probes for.
STUB_WORKER = textwrap.dedent("""\
    #!/bin/sh
    export ECC_STATE_ROOT="${ECC_STATE_ROOT:-$HOME/ecc-data}"
    export ECC_API_KEY_FILE="${ECC_API_KEY_FILE:-$HOME/.config/ecc-challenges/api-key}"
    case "$1" in
      run) [ "$2" = --help ] && exit 0 ;;
      *) : ;;
    esac
    echo "stub-worker ECC_API_KEY=${ECC_API_KEY-unset} ECC_API_KEY_FILE=$ECC_API_KEY_FILE args=$*"
    exit 0
    """)

# A worker built from an older pinned ref: it has no 'run' command, so the
# installer must fall back to the environment-variable form.
LEGACY_STUB_WORKER = textwrap.dedent("""\
    #!/bin/sh
    if [ $# -gt 0 ]; then
      echo "usage: client.py [--check | --preflight]" >&2
      exit 10
    fi
    echo "stub-worker ECC_API_KEY=${ECC_API_KEY-unset} ECC_API_KEY_FILE=$ECC_API_KEY_FILE ECC_CAMPAIGN=$ECC_CAMPAIGN"
    exit 0
    """)


# The installer tests run sh with a trimmed environment so the test's own
# settings cannot leak into it. A python3 from a tool cache (setup-python on a
# CI runner) is a shared build, and without LD_LIBRARY_PATH its loader cannot
# find libpython: every subprocess then exits 127 and the installer reports
# python3 as missing. Carry that one variable through when it is set; it says
# where libpython is, not what the installer should do.
LOADER = {name: value for name, value in os.environ.items()
          if name == "LD_LIBRARY_PATH"}


@pytest.fixture
def sandbox(tmp_path: Path, request):
    """A HOME, a fake curl and a source tarball with a stub native installer.

    Parametrize indirectly with "legacy" for a worker that predates the CLI.
    """
    worker = LEGACY_STUB_WORKER if getattr(request, "param", "options") == "legacy" else STUB_WORKER
    home = tmp_path / "home"
    home.mkdir()
    source = tmp_path / "source" / "ecc-challenges"
    native = source / "deploy/native"
    native.mkdir(parents=True)
    (native / "install.sh").write_text(textwrap.dedent("""\
        #!/bin/sh
        # stub of deploy/native/install.sh: --prefix P --no-systemd
        set -eu
        while [ $# -gt 0 ]; do case "$1" in --prefix) prefix=$2; shift 2 ;; *) shift ;; esac; done
        mkdir -p "$prefix/bin"
        cat > "$prefix/bin/ecc-worker" <<'EOF'
        """) + worker + textwrap.dedent("""\
        EOF
        chmod 0755 "$prefix/bin/ecc-worker"
        echo '{"backends":["cpu"]}'
        """))
    tarball = tmp_path / "source.tar.gz"
    with tarfile.open(tarball, "w:gz") as tar:
        tar.add(source, arcname="ecc-challenges-stub")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        # fake curl: the source tarball, or the campaigns probe
        case "$*" in
          *codeload*) cat "{tarball}" ;;
          *campaigns*) cat "$HOME/campaigns.json" ;;
          *) echo "unexpected curl $*" >&2; exit 99 ;;
        esac
        """))
    curl.chmod(0o755)
    (home / "campaigns.json").write_text('{"multicurve_enabled": false}')
    env = {
        "PATH": f"{bin_dir}:{os.environ['PATH']}", "HOME": str(home),
        "ECC_CAMPAIGN": "eccp-131", "PYTHON": sys.executable, **LOADER,
        # These tests pin the no-service path: the command the installer
        # prints and the worker it starts in this terminal. Without it the
        # result would depend on whether the host running the suite has
        # launchd or a user systemd, which is not what is under test.
        "ECC_SERVICE": "no",
    }
    return home, env


def run_installer(env: dict[str, str], **extra: str) -> subprocess.CompletedProcess[str]:
    # start_new_session drops the controlling terminal, so the installer takes
    # its no-terminal path whatever the suite was started from. Without it a
    # developer running pytest from a terminal gets /dev/tty, the installer
    # prompts for a key, and the call blocks until the timeout.
    return subprocess.run(["sh", str(INSTALLER)], env={**env, **extra}, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=60, start_new_session=True)


def reap(pid: int, fd: int, output: bytes) -> int:
    """Wait for the installer, killing it if it is still on the terminal.

    A plain waitpid here is unbounded: when the installer blocks on a prompt
    the test never returns and `pytest tests` never finishes. Report that as
    this test's failure instead of the whole suite's.
    """
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        done, status = os.waitpid(pid, os.WNOHANG)
        if done:
            os.close(fd)
            return status
        time.sleep(0.05)
    os.kill(pid, signal.SIGKILL)
    os.waitpid(pid, 0)
    os.close(fd)
    pytest.fail("the installer never finished:\n" + output.decode(errors="replace"))


def key_file(home: Path) -> Path:
    return home / ".config/ecc-challenges/api-key"


def test_env_key_is_validated_saved_privately_and_not_prompted_for(sandbox):
    home, env = sandbox
    result = run_installer(env, ECC_API_KEY=f" {KEY}\n")
    assert result.returncode == 0, result.stderr
    assert "paste the API key" not in result.stdout
    assert f"saved the key to {key_file(home)}" in result.stdout
    assert key_file(home).read_text() == KEY + "\n"
    assert stat.S_IMODE(key_file(home).stat().st_mode) == 0o600
    # The printed command is the simple one; the key file is the wrapper's default.
    assert "ecc-worker\" run --campaign eccp-131" in result.stdout
    assert "ECC_API_KEY_FILE=" not in result.stdout


def test_env_key_replaces_a_stale_key_file(sandbox):
    home, env = sandbox
    key_file(home).parent.mkdir(parents=True)
    key_file(home).write_text("ecc1_truncated\n")
    result = run_installer(env, ECC_API_KEY=KEY)
    assert result.returncode == 0, result.stderr
    assert key_file(home).read_text() == KEY + "\n"


def test_malformed_env_key_is_refused_before_anything_is_saved(sandbox):
    home, env = sandbox
    result = run_installer(env, ECC_API_KEY="ecc1_not-a-key")
    assert result.returncode == 1
    assert "ECC_API_KEY is not a valid API key" in result.stderr
    assert not key_file(home).exists()


def test_stale_key_file_is_not_handed_to_the_worker_without_a_terminal(sandbox):
    home, env = sandbox
    key_file(home).parent.mkdir(parents=True)
    key_file(home).write_text("ecc1_truncated\n")
    result = run_installer(env)
    assert result.returncode == 1
    assert "is not valid; it will be replaced" in result.stdout
    assert "no valid API key" in result.stderr
    assert key_file(home).read_text() == "ecc1_truncated\n"


def test_valid_key_file_is_kept(sandbox):
    home, env = sandbox
    key_file(home).parent.mkdir(parents=True)
    key_file(home).write_text(KEY + "\n")
    result = run_installer(env)
    assert result.returncode == 0, result.stderr
    assert "saved the key" not in result.stdout
    assert key_file(home).read_text() == KEY + "\n"


def test_worker_starts_with_the_key_file_only(sandbox):
    """With a terminal, the installer starts the worker with ECC_API_KEY dropped
    from the environment: the worker refuses a key given both ways."""
    home, env = sandbox
    (home / "campaigns.json").write_text('{"multicurve_enabled": true}')
    pid, fd = pty.fork()
    if pid == 0:  # pragma: no cover - child
        os.execve("/bin/sh", ["sh", str(INSTALLER)], {**env, "ECC_API_KEY": KEY})
    output = b""
    answered = False
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], 1)
        if not ready:
            continue
        try:
            chunk = os.read(fd, 4096)
        except OSError:
            break
        if not chunk:
            break
        output += chunk
        if not answered and b"Start the worker now?" in output:
            os.write(fd, b"y\n")
            answered = True
    status = reap(pid, fd, output)
    text = output.decode(errors="replace")
    assert os.waitstatus_to_exitcode(status) == 0, text
    assert answered, text
    assert f"stub-worker ECC_API_KEY=unset ECC_API_KEY_FILE={key_file(home)}" in text
    assert "args=run --campaign eccp-131" in text
    assert key_file(home).read_text() == KEY + "\n"


@pytest.mark.parametrize("sandbox", ["legacy"], indirect=True)
def test_a_worker_without_the_run_command_still_gets_a_working_command(sandbox):
    """The build comes from a pinned ref that may predate the CLI, so the
    installer asks the binary it built and prints the form that one takes."""
    home, env = sandbox
    result = run_installer(env, ECC_API_KEY=KEY)
    assert result.returncode == 0, result.stderr
    assert "run --campaign" not in result.stdout
    assert f'ECC_CAMPAIGN=eccp-131 ECC_STATE_DIR="{home}/ecc-data/eccp-131"' in result.stdout
    assert f'ECC_API_KEY_FILE="{key_file(home)}"' in result.stdout


class TestNativeInstallerSources:
    """Every file the native installers copy has to be in the repository.

    `worker/protocol.py` was deleted with protocol 1 but stayed in both copy
    lists, so `install.sh` died on `cp: cannot stat` and the native install was
    broken on main for days before a runner was free to report it.
    """

    @staticmethod
    def copied_paths(script: Path, pattern: str) -> list[str]:
        found = []
        for line in script.read_text().splitlines():
            if not line.startswith(pattern):
                continue
            found += re.findall(r"\$repo[/\\]([A-Za-z0-9_./\\-]+)", line)
        return found

    def test_the_unix_installer_copies_only_files_that_exist(self):
        copied = self.copied_paths(ROOT / "deploy/native/install.sh", "cp ")
        assert "worker/client.py" in copied, "the copy list was not found; fix this test"
        missing = [name for name in copied if not (ROOT / name).exists()]
        assert missing == []

    def test_the_windows_installer_copies_only_files_that_exist(self):
        copied = self.copied_paths(ROOT / "deploy/native/install.ps1", "Copy-Item ")
        assert any(name.endswith("client.py") for name in copied), \
            "the copy list was not found; fix this test"
        missing = [name for name in copied if not (ROOT / name.replace("\\", "/")).exists()]
        assert missing == []

    def test_both_installers_carry_the_same_worker_modules(self):
        unix = {Path(name).name for name in
                self.copied_paths(ROOT / "deploy/native/install.sh", "cp ")
                if name.startswith("worker/")}
        windows = {Path(name.replace("\\", "/")).name for name in
                   self.copied_paths(ROOT / "deploy/native/install.ps1", "Copy-Item ")
                   if name.startswith("worker")}
        assert unix == windows
