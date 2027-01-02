#!/usr/bin/env python3
"""Report whether the deployed site still serves what this commit serves.

Nothing else in the repository compares the live origin with a commit. CI
builds the web image (`images` in ci.yml) but never pushes it, and `deploy`
there is a static check of the worker manifests; the release itself is an
operator running scripts/publish_images.py and scripts/deploy_service.py
against ECS. So main can move and the site stay where it was, with nothing
saying so. That is how /algorithms came to 404 in production for hours after
it merged.

For every public path this checkout serves, the script asks the live origin
for the same path and compares the outcome:

  missing   this commit serves the page; the live origin does not
  redirect   this commit redirects the path; the live origin sends it
             somewhere else, or serves it directly
  removed    this commit no longer serves the page; the live origin still does

Only a 404 here counts as "removed": this run has no database, so an endpoint
that needs one answers 503 while being perfectly present, and /health does.

It compares outcomes, never bodies: the live pages carry live figures, so
equal bodies would be the wrong test. A clean run means the deployment is not
behind this commit in the set of pages it serves -- it does not prove the two
are the same build, which only an image digest can.

The path list is the application's own: the sitemap it generates, plus every
literal GET route, so a redirect the sitemap omits on purpose (/pollard-rho)
is still compared. Paths robots.txt disallows are left out.

Run:  python3 scripts/check_live_site.py [--origin https://ecc-challenges.com]
      python3 scripts/check_live_site.py --json

Exit status is 0 when the live origin matches, 1 when it is behind, and 2 when
the check could not be completed -- the live origin was unreachable, or the
check itself failed to run. Only 1 is a drift verdict, and nothing else may
produce it: a scheduled runner keys its alarm on the status, so a missing
dependency or an import error exiting 1 would report a stale deployment that
was never compared. .github/workflows/live-drift.yml is that runner.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

DEFAULT_ORIGIN = "https://ecc-challenges.com"
# Identify the checker without naming anyone: this runs against a public site.
USER_AGENT = "ecc-challenges-live-check/1"
TIMEOUT = 20


class OfflineDB:
    """Refuses at once, so pages render their "unavailable" form without a wait."""

    @contextmanager
    def connection(self):
        raise RuntimeError("no database for a live-site comparison")
        yield  # pragma: no cover


def local_app():
    """The site as this checkout serves it, with no database behind it.

    A page that needs live figures renders its "unavailable" form, which is
    enough: the comparison is over which paths are served, not their numbers.
    """
    from ecc_challenges.app import create_app

    settings = SimpleNamespace(
        database_url="", region="us-west-2", bucket="unused", stream_id="live-check",
        github_client_id="test-id", github_client_secret="test-secret",
        session_secret="s" * 48, public_origin=DEFAULT_ORIGIN, multicurve_enabled=True,
        public_worker_image="example.invalid/image@sha256:" + "a" * 64,
        public_cpu_worker_image="example.invalid/cpu@sha256:" + "b" * 64)
    return create_app(settings, db=OfflineDB(),
                      storage=SimpleNamespace(s3=None, bucket="unused", stream_id="live-check"))


def disallowed(client) -> tuple[str, ...]:
    """The prefixes robots.txt keeps crawlers out of, read rather than copied."""
    body = client.get("/robots.txt").text
    return tuple(line.split(":", 1)[1].strip()
                 for line in body.splitlines() if line.startswith("Disallow:"))


def route_paths(app) -> set[str]:
    """Every literal GET path the application serves, routers included.

    This FastAPI keeps an included router as one opaque route and hides the
    real ones behind its `original_router`, so a flat pass over `app.routes`
    quietly misses /install, /download and everything else served that way.
    A drift check that silently covers less than it claims is worse than none,
    so this descends, and tests/test_check_live_site.py pins what it finds.
    """
    found: set[str] = set()

    def walk(routes, prefix: str = "") -> None:
        for route in routes:
            nested = getattr(route, "original_router", None)
            if nested is not None:
                walk(getattr(nested, "routes", ()), prefix + (getattr(nested, "prefix", "") or ""))
                continue
            methods = getattr(route, "methods", None) or ()
            path = prefix + (getattr(route, "path", "") or "")
            if not methods and getattr(route, "routes", None):  # a mounted sub-application
                walk(route.routes, path)
                continue
            if path and "{" not in path and "GET" in methods:
                found.add(path)

    walk(app.routes)
    return found


def candidate_paths(app, client) -> list[str]:
    paths = {"/"} | route_paths(app)
    for url in re.findall(r"<loc>([^<]+)</loc>", client.get("/sitemap.xml").text):
        paths.add(urlsplit(url).path)
    private = disallowed(client)
    return sorted(p for p in paths if not any(p.startswith(prefix) for prefix in private))


def outcome(status: int, location: str | None) -> dict:
    return {"status": status, "location": location}


def live(origin: str, path: str) -> dict:
    """Ask the live origin, without following redirects."""
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    opener = urllib.request.build_opener(NoRedirect)
    request = urllib.request.Request(origin + path, headers={"User-Agent": USER_AGENT})
    try:
        with opener.open(request, timeout=TIMEOUT) as response:
            return outcome(response.status, response.headers.get("Location"))
    except urllib.error.HTTPError as error:
        return outcome(error.code, error.headers.get("Location"))


def compare(path: str, here: dict, there: dict) -> dict | None:
    """One verdict, or None when the live origin matches this commit."""
    here_ok, there_ok = here["status"] < 400, there["status"] < 400
    if here_ok and not there_ok:
        return {"path": path, "drift": "missing", "here": here, "live": there,
                "detail": f"this commit serves {path}; the live origin answers {there['status']}"}
    if here["status"] in (301, 302, 307, 308):
        here_to = urlsplit(here["location"] or "").path
        there_to = urlsplit(there["location"] or "").path
        if here_to != there_to:
            return {"path": path, "drift": "redirect", "here": here, "live": there,
                    "detail": f"this commit redirects {path} to {here_to}; the live origin "
                              + (f"redirects to {there_to}" if there_to
                                 else f"answers {there['status']} directly")}
    if here["status"] == 404 and there_ok:
        return {"path": path, "drift": "removed", "here": here, "live": there,
                "detail": f"this commit does not serve {path}; the live origin still does"}
    return None


def run(origin: str) -> dict:
    from starlette.testclient import TestClient

    # The degraded pages are what this run wants; their warnings are not.
    logging.getLogger("ecc_challenges").setLevel(logging.CRITICAL)
    app = local_app()
    with TestClient(app, base_url=DEFAULT_ORIGIN) as client:
        paths = candidate_paths(app, client)
        drift, unreachable = [], []
        for path in paths:
            response = client.get(path, follow_redirects=False)
            here = outcome(response.status_code, response.headers.get("location"))
            try:
                there = live(origin, path)
            except (urllib.error.URLError, OSError, TimeoutError) as error:
                unreachable.append({"path": path, "error": str(error)})
                continue
            verdict = compare(path, here, there)
            if verdict:
                drift.append(verdict)
    return {"format": "live-site-drift-v1", "origin": origin, "checked": len(paths),
            "behind": bool(drift), "drift": drift, "unreachable": unreachable}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--origin", default=DEFAULT_ORIGIN,
                        help=f"origin to compare against (default {DEFAULT_ORIGIN})")
    parser.add_argument("--json", action="store_true", help="print the receipt as JSON")
    args = parser.parse_args()

    origin = args.origin.rstrip("/")
    if urlsplit(origin).scheme != "https":
        parser.error("--origin must be an HTTPS origin")

    try:
        receipt = run(origin)
    except Exception as error:
        # Deliberately broad. Any failure to *complete* the comparison -- an
        # uninstalled dependency, a renamed route, a TestClient that will not
        # start -- must not leave the process exiting 1, because 1 is read as
        # "the deployment is behind". Losing the traceback is the lesser harm;
        # reporting drift that was never measured is the greater one.
        print(f"could not check {origin}: {type(error).__name__}: {error}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(receipt, indent=2))
    else:
        print(f"{receipt['checked']} public paths compared with {origin}")
        for row in receipt["drift"]:
            print(f"  {row['drift']:<9} {row['detail']}")
        for row in receipt["unreachable"]:
            print(f"  unreachable {row['path']}: {row['error']}")
        if not receipt["drift"] and not receipt["unreachable"]:
            print("  the live origin serves every page this commit serves")

    if receipt["unreachable"] and not receipt["drift"]:
        return 2
    return 1 if receipt["behind"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
