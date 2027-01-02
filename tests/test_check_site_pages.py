"""scripts/check_site_pages.sh must pass a good release and fail a regression.

site_deploy.sh used to promote a release on one signal: a 200 from /health,
which is {"ok":true} and says nothing about what the site serves. These tests
pin the replacement. Each case serves captured page bodies over plain HTTP --
the real ones for the positive control, one mutated field for each regression
-- so they exercise the script itself, not a stand-in for it.

Every mutation here leaves /health answering 200: that is the point. The old
check passed all of them.
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import subprocess
import threading

from fastapi.testclient import TestClient
import pytest

from ecc_challenges.catalog import CHALLENGES
from test_catalog import application

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_site_pages.sh"
SOLVED = sorted(c.id for c in CHALLENGES if c.solved_in_2009)
OPEN = sorted(c.id for c in CHALLENGES if not c.solved_in_2009)


@pytest.fixture(scope="module")
def pages() -> dict[str, str]:
    """The three pages the check reads, as this checkout serves them."""
    with TestClient(application(multicurve_enabled=True),
                    base_url="https://ecc-challenges.com") as client:
        bodies = {path: client.get(path).text for path in ("/", "/status")}
    # The fake database in these tests fails the health query, so /health would
    # be the 503 document. The deployed host answers this one when it is well,
    # and a release that does not is covered by its own case below.
    bodies["/health"] = '{"ok":true}'
    return bodies


def serve(bodies: dict[str, str], codes: dict[str, int] | None = None) -> str:
    """Serve `bodies` on a loopback port and return the origin URL."""
    codes = codes or {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - BaseHTTPRequestHandler's name
            path = self.path
            if path not in bodies:
                self.send_error(404)
                return
            payload = bodies[path].encode()
            self.send_response(codes.get(path, 200))
            self.send_header("content-type", "text/html; charset=utf-8")
            self.send_header("content-length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_address[1]}"


def run(origin: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(SCRIPT), "--source", str(ROOT), "--origin", origin],
        capture_output=True, text=True, timeout=180)


def test_a_release_that_serves_the_catalogue_passes(pages):
    result = run(serve(dict(pages)))
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"serves all {len(CHALLENGES)} challenges" in result.stdout


def test_a_challenge_missing_from_the_home_ladder_fails(pages):
    bodies = dict(pages)
    bodies["/"] = bodies["/"].replace(
        f'<a class="rung is-solved tone-done" href="/results/{SOLVED[0]}">', "<a>", 1)
    result = run(serve(bodies))
    assert result.returncode == 1
    assert "challenge rows" in result.stdout


def test_an_open_challenge_shown_as_solved_on_the_home_page_fails(pages):
    """A catalogue rule that links an unsolved challenge to a published key."""
    bodies = dict(pages)
    bodies["/"] = bodies["/"].replace(
        f'href="/challenges/{OPEN[0]}"', f'href="/results/{OPEN[0]}"', 1)
    result = run(serve(bodies))
    assert result.returncode == 1
    assert f"/results/{OPEN[0]}" in result.stdout


def test_a_solved_challenge_reopened_on_status_fails(pages):
    """The wrong solved/open state: /health cannot see it, this does."""
    bodies = dict(pages)
    bodies["/status"] = bodies["/status"].replace(
        '<tr class="solved">', '<tr class="open">', 1)
    result = run(serve(bodies))
    assert result.returncode == 1
    assert "solved rows" in result.stdout


def test_a_status_page_that_lost_its_table_fails(pages):
    """A template regression that still returns 200."""
    bodies = dict(pages)
    bodies["/status"] = re.sub(r'<table class="challenge-status[^"]*">', "<table>",
                               bodies["/status"])
    result = run(serve(bodies))
    assert result.returncode == 1
    assert "challenge-status tables" in result.stdout


def test_a_page_that_errors_fails_even_when_health_is_fine(pages):
    result = run(serve(dict(pages), codes={"/status": 500}))
    assert result.returncode == 1
    assert "/status answered 500" in result.stdout


def test_an_unhealthy_health_endpoint_still_fails(pages):
    """The old signal is kept, not replaced: this script is the whole check."""
    bodies = dict(pages)
    bodies["/health"] = '{"ok":false,"detail":"database is unavailable"}'
    result = run(serve(bodies, codes={"/health": 503}))
    assert result.returncode == 1
    assert "/health answered 503" in result.stdout


def test_the_check_refuses_a_source_tree_it_cannot_read(pages, tmp_path):
    result = subprocess.run(
        ["bash", str(SCRIPT), "--source", str(tmp_path), "--origin", serve(dict(pages))],
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 2
    assert "src/ecc_challenges" in result.stderr
