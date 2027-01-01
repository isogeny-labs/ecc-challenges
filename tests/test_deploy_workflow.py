"""The site's deploy path, checked without a cloud account.

Merging used to change nothing on ecc-challenges.com, so the live build drifted
days behind main. `.github/workflows/deploy.yml` and `deploy/gcp/rollout.sh`
close that. The parts worth locking down are the ones whose failure is silent:
a rollout that keeps the old containers and reports success, a deploy by moving
tag rather than by digest, or a workflow that stops being triggered by a merge.

`rollout.sh` is run for real here. Every case below returns before the script
reaches `docker`, so these tests need no Docker, no VM and no network.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "deploy.yml"
ROLLOUT = ROOT / "deploy" / "gcp" / "rollout.sh"

DIGEST = "sha256:" + "ab" * 32
WEB = f"us-east1-docker.pkg.dev/p/r/web@{DIGEST}"
AUDIT = f"us-east1-docker.pkg.dev/p/r/audit@{DIGEST}"

COMPOSE_HONOURING_CONTRACT = """\
services:
  web:
    image: ${ECC_WEB_IMAGE}
  audit:
    image: ${ECC_AUDIT_IMAGE}
"""


# A compose stub, so a rollout can be run end to end with no Docker, no images
# and no VM. The web container is "healthy" unless the digest written into
# deploy.env is BAD_DIGEST, which is how a bad build is simulated.
DOCKER_STUB = """#!/bin/sh
echo "docker $*" >> "$STUB_LOG"
case "$*" in
  *" exec -T web python"*)
    grep -q "%s" "$STUB_HOST/deploy.env" && exit 1
    exit 0 ;;
esac
exit 0
"""

BAD_DIGEST = "sha256:" + "33" * 32


def run_rollout(*args: str, stub_dir: Path | None = None,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    # A stray docker on PATH would turn a guard test into a real rollout, so
    # PATH is built here rather than inherited.
    path = "/usr/bin:/bin"
    if stub_dir is not None:
        path = f"{stub_dir}:{path}"
    environ = {"PATH": path, "HOME": os.environ.get("HOME", "/tmp")}
    environ.update(env or {})
    return subprocess.run(
        ["/bin/sh", str(ROLLOUT), *args],
        capture_output=True, text=True, timeout=120, env=environ,
    )


@pytest.fixture
def docker_stub(tmp_path: Path, host: Path):
    """A fake `docker` on PATH, plus the env the stub and script need."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    docker = stub_dir / "docker"
    docker.write_text(DOCKER_STUB % BAD_DIGEST)
    docker.chmod(0o755)
    log = tmp_path / "docker.log"
    return stub_dir, {"STUB_LOG": str(log), "STUB_HOST": str(host)}, log


def image(kind: str, digest: str) -> str:
    return f"us-east1-docker.pkg.dev/p/r/{kind}@{digest}"


@pytest.fixture
def host(tmp_path: Path) -> Path:
    (tmp_path / "compose.yaml").write_text(COMPOSE_HONOURING_CONTRACT)
    return tmp_path


@pytest.fixture
def workflow() -> dict:
    # PyYAML reads the `on:` key as the boolean True (YAML 1.1), which is why
    # this is looked up as True rather than "on" below.
    return yaml.safe_load(WORKFLOW.read_text())


class TestWorkflowTriggers:
    def test_every_merge_to_main_deploys(self, workflow):
        assert workflow[True]["push"]["branches"] == ["main"]

    def test_a_deploy_can_be_run_by_hand(self, workflow):
        assert "workflow_dispatch" in workflow[True]

    def test_pull_requests_do_not_deploy(self, workflow):
        assert "pull_request" not in workflow[True]
        assert "pull_request_target" not in workflow[True]

    def test_the_run_can_mint_an_oidc_token(self, workflow):
        assert workflow["permissions"]["id-token"] == "write"

    def test_no_stored_credential_is_read(self, workflow):
        """Authentication is Workload Identity Federation, so a `secrets.`
        reference would mean a key crept back in."""
        assert "secrets." not in WORKFLOW.read_text()

    def test_a_rollout_in_flight_is_never_cancelled(self, workflow):
        concurrency = workflow["jobs"]["deploy"]["concurrency"] \
            if "concurrency" in workflow["jobs"]["deploy"] else workflow["concurrency"]
        assert concurrency["cancel-in-progress"] is False

    def test_the_job_stays_off_github_hosted_runners(self, workflow):
        # Owner decision, 2026-12-20; .github/scripts/check_runner_labels.py
        # is the general gate, this keeps the deploy honest on its own.
        assert "vars.RUNS_ON" in workflow["jobs"]["deploy"]["runs-on"]

    def test_the_vm_runs_the_script_this_repository_ships(self, workflow):
        steps = workflow["jobs"]["deploy"]["steps"]
        assert any("deploy/gcp/rollout.sh" in step.get("run", "") for step in steps)
        assert ROLLOUT.exists()


class TestRolloutRefusesToDeployTheWrongThing:
    def test_a_tag_is_not_deployable(self, host):
        """A tag moves. Deploying `:main` would make the digest CI verified and
        the bytes the VM runs two different things."""
        result = run_rollout("--dir", str(host),
                             "--web", "us-east1-docker.pkg.dev/p/r/web:main",
                             "--audit", AUDIT)
        assert result.returncode == 2
        assert "pinned by digest" in result.stderr

    def test_a_tagged_audit_image_is_refused_too(self, host):
        result = run_rollout("--dir", str(host), "--web", WEB,
                             "--audit", "us-east1-docker.pkg.dev/p/r/audit:main")
        assert result.returncode == 2
        assert "pinned by digest" in result.stderr

    @pytest.mark.parametrize("args", [
        ("--audit", AUDIT),                      # no --web
        ("--web", WEB),                          # no --audit
    ])
    def test_both_images_are_required(self, host, args):
        result = run_rollout("--dir", str(host), *args)
        assert result.returncode == 2
        assert "is required" in result.stderr

    def test_an_unknown_argument_stops_the_deploy(self, host):
        result = run_rollout("--dir", str(host), "--web", WEB,
                             "--audit", AUDIT, "--force")
        assert result.returncode == 2
        assert "unknown argument --force" in result.stderr

    def test_a_missing_directory_is_not_created(self, tmp_path):
        absent = tmp_path / "nowhere"
        result = run_rollout("--dir", str(absent), "--web", WEB, "--audit", AUDIT)
        assert result.returncode == 1
        assert "does not exist" in result.stderr
        assert not absent.exists()

    def test_a_directory_without_a_compose_file_is_an_error(self, tmp_path):
        result = run_rollout("--dir", str(tmp_path), "--web", WEB, "--audit", AUDIT)
        assert result.returncode == 1
        assert "no compose.yaml" in result.stderr


class TestRolloutRefusesASilentNoOp:
    """The failure this guards against is the quiet one: compose files that
    hard-code their image tags accept `pull` and `up -d` happily and keep
    serving the old code, so the deploy goes green and nothing changes."""

    def test_a_compose_file_that_hardcodes_images_is_refused(self, tmp_path):
        (tmp_path / "compose.yaml").write_text(
            "services:\n  web:\n    image: ecc-challenges-web:latest\n")
        result = run_rollout("--dir", str(tmp_path), "--web", WEB, "--audit", AUDIT)
        assert result.returncode == 1
        assert "ECC_WEB_IMAGE" in result.stderr

    def test_naming_only_the_web_variable_is_not_enough(self, tmp_path):
        (tmp_path / "compose.yaml").write_text(
            "services:\n  web:\n    image: ${ECC_WEB_IMAGE}\n"
            "  audit:\n    image: audit:pinned\n")
        result = run_rollout("--dir", str(tmp_path), "--web", WEB, "--audit", AUDIT)
        assert result.returncode == 1
        assert "ECC_AUDIT_IMAGE" in result.stderr

    def test_nothing_is_written_when_the_contract_is_broken(self, tmp_path):
        (tmp_path / "compose.yaml").write_text("services:\n  web:\n    image: x:1\n")
        run_rollout("--dir", str(tmp_path), "--web", WEB, "--audit", AUDIT)
        assert not (tmp_path / "deploy.env").exists()


class TestSetupStaysIdempotentlyDocumented:
    def test_every_variable_the_workflow_reads_is_documented(self):
        """A variable the workflow reads but nobody is told to set is a deploy
        that fails the first time it matters."""
        readme = (ROOT / "deploy" / "gcp" / "README.md").read_text()
        text = WORKFLOW.read_text()
        used = set(re.findall(r"vars\.([A-Z0-9_]+)", text))
        assert "GCP_PROJECT_ID" in used, "the variable scan found nothing"
        for name in used:
            assert name in readme, f"{name} is read by the workflow but not documented"


class TestRolloutEndToEnd:
    """The whole script, against the compose stub: what it writes, what it
    restarts, and what it does when the new build never becomes healthy."""

    def deploy(self, host, docker_stub, digest, timeout="10"):
        stub_dir, env, log = docker_stub
        result = run_rollout("--dir", str(host), "--timeout", timeout,
                             "--web", image("web", digest),
                             "--audit", image("audit", digest),
                             stub_dir=stub_dir, env=env)
        return result, log.read_text() if log.exists() else ""

    def test_a_deploy_pins_both_images_by_digest(self, host, docker_stub):
        first = "sha256:" + "11" * 32
        result, _ = self.deploy(host, docker_stub, first)
        assert result.returncode == 0, result.stderr
        written = (host / "deploy.env").read_text()
        assert f"ECC_WEB_IMAGE={image('web', first)}" in written
        assert f"ECC_AUDIT_IMAGE={image('audit', first)}" in written

    def test_a_deploy_pulls_before_it_restarts(self, host, docker_stub):
        _, log = self.deploy(host, docker_stub, "sha256:" + "11" * 32)
        assert log.index("pull") < log.index("up -d"), log

    def test_a_second_deploy_replaces_the_first(self, host, docker_stub):
        self.deploy(host, docker_stub, "sha256:" + "11" * 32)
        second = "sha256:" + "22" * 32
        result, _ = self.deploy(host, docker_stub, second)
        assert result.returncode == 0, result.stderr
        assert image("web", second) in (host / "deploy.env").read_text()

    def test_a_bad_build_is_rolled_back_to_its_predecessor(self, host, docker_stub):
        """The point of the whole script: a build that does not come up
        healthy must leave the site on the last good images, not down."""
        good = "sha256:" + "22" * 32
        self.deploy(host, docker_stub, good)

        result, _ = self.deploy(host, docker_stub, BAD_DIGEST)

        assert result.returncode == 1, "a failed rollout must fail the job"
        assert "rolled back" in result.stderr
        assert image("web", good) in (host / "deploy.env").read_text()
        assert BAD_DIGEST not in (host / "deploy.env").read_text()

    def test_a_bad_first_deploy_says_there_is_nothing_to_roll_back_to(
            self, host, docker_stub):
        result, _ = self.deploy(host, docker_stub, BAD_DIGEST)
        assert result.returncode == 1
        assert "nothing to roll back to" in result.stderr
