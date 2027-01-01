"""The VM-side release script, driven against stubs.

The production compose file lives on the VM, not in this repository, so this
is the only thing that exercises `scripts/site_deploy.sh`. Every external
command it calls -- sudo, docker, gsutil, curl, sleep -- is stubbed, so these
tests need no Docker, no VM, no network and no real waiting.

What they pin down is the migration step. It used to read

    sudo docker compose up -d init || true   # migrations; idempotent

which could not fail for two independent reasons: `|| true` discarded the
status, and `up -d` returns once the container has *started*, so the
migration's own exit code was never read even without it. It also ran after
the app services had been restarted. A failed migration was therefore
invisible and the new image served against a schema that was never migrated.
"""
from __future__ import annotations

import os
import re
import subprocess
import tarfile
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "site_deploy.sh"
SHA = "0123456789abcdef0123456789abcdef01234567"

# Records every call, then behaves as the test asked. `compose run` is the
# migration step; its exit status is what these tests turn up and down.
DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  *"compose run"*) exit "${MIGRATION_EXIT:-0}" ;;
esac
exit 0
"""

SUDO_STUB = """#!/bin/sh
exec "$@"
"""

GSUTIL_STUB = """#!/bin/sh
echo "gsutil $*" >> "$STUB_LOG"
# `gsutil -q cp SRC DST`: hand over the fixture the test prepared.
for last; do :; done
cp "$FIXTURE_TGZ" "$last"
"""

CURL_STUB = """#!/bin/sh
printf '%s' "${HEALTH_CODE:-200}"
"""

# Real sleeps would make the health-check failure path take ten minutes.
SLEEP_STUB = """#!/bin/sh
exit 0
"""


@pytest.fixture
def deploy(tmp_path: Path):
    """Run site_deploy.sh in a sandbox; return a callable and the call log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("docker", DOCKER_STUB), ("sudo", SUDO_STUB),
                       ("gsutil", GSUTIL_STUB), ("curl", CURL_STUB),
                       ("sleep", SLEEP_STUB)):
        path = bin_dir / name
        path.write_text(body)
        path.chmod(0o755)

    # The source archive the workflow would have uploaded.
    fixture = tmp_path / "src.tar.gz"
    payload = tmp_path / "payload"
    payload.mkdir()
    (payload / "Dockerfile.web").write_text("FROM scratch\n")
    (payload / "Dockerfile.audit").write_text("FROM scratch\n")
    with tarfile.open(fixture, "w:gz") as tar:
        for item in sorted(payload.iterdir()):
            tar.add(item, arcname=item.name)

    home = tmp_path / "home"
    deploy_dir = home / "ecc-challenges-deploy"
    deploy_dir.mkdir(parents=True)
    log = tmp_path / "calls.log"

    def run(migration_exit: int = 0, health_code: str = "200"):
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "HOME": str(home),
            "STUB_LOG": str(log),
            "FIXTURE_TGZ": str(fixture),
            "MIGRATION_EXIT": str(migration_exit),
            "HEALTH_CODE": health_code,
            "ECC_DEPLOY_HOME": str(home),
            "ECC_DEPLOY_DIR": str(deploy_dir),
        }
        result = subprocess.run(["/bin/bash", str(SCRIPT), SHA],
                                capture_output=True, text=True, timeout=180, env=env)
        # The script redirects through `tee` in a process substitution, which
        # can still be flushing when bash exits.
        for _ in range(20):
            if log.exists():
                break
            time.sleep(0.05)
        return result, log.read_text() if log.exists() else ""

    run.home = home
    run.log_file = home / "site-releases" / "deploy.log"
    return run


def calls(log: str, pattern: str) -> list[str]:
    return [line for line in log.splitlines() if re.search(pattern, line)]


def deploy_log(deploy) -> str:
    for _ in range(20):
        if deploy.log_file.exists():
            text = deploy.log_file.read_text()
            if text:
                return text
        time.sleep(0.05)
    return ""


class TestTheMigrationStepCanFail:
    """The defect: a failed migration could not stop or even mark the deploy."""

    def test_a_failed_migration_fails_the_deploy(self, deploy):
        result, _ = deploy(migration_exit=1)
        assert result.returncode == 1

    def test_a_failed_migration_does_not_restart_the_app(self, deploy):
        """The whole point. New code must not serve a schema that was never
        migrated; leaving the old code up is stale but consistent."""
        _, log = deploy(migration_exit=1)
        assert calls(log, r"compose run --rm init"), "migrations never ran"
        assert not calls(log, r"compose up -d web"), \
            "the app was restarted after migrations failed"

    def test_a_failed_migration_restores_the_previous_images(self, deploy):
        _, log = deploy(migration_exit=1)
        assert calls(log, r"tag ecc-challenges-web:rollback ecc-challenges-web:deploy")
        assert calls(log, r"tag ecc-challenges-audit:rollback ecc-challenges-audit:deploy")

    def test_a_failed_migration_says_so_in_the_log(self, deploy):
        deploy(migration_exit=1)
        assert "FAILED migrations" in deploy_log(deploy)

    def test_the_health_check_is_never_reached(self, deploy):
        """A deploy that stopped at migrations must not then report healthy
        because the *old* containers are still answering /health."""
        result, _ = deploy(migration_exit=1)
        assert "healthy" not in deploy_log(deploy)
        assert result.returncode == 1


class TestTheHappyPath:
    def test_a_clean_deploy_succeeds(self, deploy):
        result, _ = deploy()
        assert result.returncode == 0
        assert "healthy" in deploy_log(deploy)

    def test_migrations_run_before_the_app_restarts(self, deploy):
        _, log = deploy()
        order = log.splitlines()
        migrate = next(i for i, line in enumerate(order) if "compose run --rm init" in line)
        restart = next(i for i, line in enumerate(order) if "compose up -d web" in line)
        assert migrate < restart, "the app was restarted before migrations ran"

    def test_migrations_run_after_the_new_images_are_promoted(self, deploy):
        """Migrations come from the new image, so the promotion has to precede
        them -- otherwise the old image's migrations would be applied."""
        _, log = deploy()
        order = log.splitlines()
        promote = next(i for i, line in enumerate(order)
                       if f"tag ecc-challenges-web:{SHA} ecc-challenges-web:deploy" in line)
        migrate = next(i for i, line in enumerate(order) if "compose run --rm init" in line)
        assert promote < migrate


class TestHealthCheckRollbackStillWorks:
    """Behaviour that predates this change, kept under test so the migration
    fix cannot quietly break it."""

    def test_an_unhealthy_deploy_fails_and_rolls_back(self, deploy):
        result, log = deploy(health_code="503")
        assert result.returncode == 1
        assert calls(log, r"tag ecc-challenges-web:rollback ecc-challenges-web:deploy")
        assert calls(log, r"compose up -d web"), "the rollback never restarted the app"

    def test_an_unhealthy_deploy_does_run_migrations_first(self, deploy):
        _, log = deploy(health_code="503")
        assert calls(log, r"compose run --rm init")


class TestTheDefectCannotReturn:
    """Textual guards. The two spellings that made the failure invisible are
    cheap to reintroduce and expensive to notice."""

    @staticmethod
    def code_lines() -> list[str]:
        """Code only: the comment above the fix quotes the old spellings."""
        return [line for line in SCRIPT.read_text().splitlines()
                if line.strip() and not line.lstrip().startswith("#")]

    def test_migrations_are_not_started_with_up_d(self):
        for line in self.code_lines():
            assert "up -d init" not in line, \
                "`up -d` returns when the container starts, so it cannot report " \
                f"a failed migration: {line.strip()}"

    def test_the_migration_status_is_not_discarded(self):
        for line in self.code_lines():
            if "init" in line and "compose" in line:
                assert "|| true" not in line, f"migration status discarded: {line.strip()}"

    def test_the_guard_would_catch_the_old_line(self):
        """The guard is only worth having if it fails on the defect."""
        old = "sudo docker compose up -d init || true   # migrations; idempotent"
        assert "up -d init" in old and "|| true" in old
