"""The drift check's verdicts and path list, without touching the network.

scripts/check_live_site.py is the only thing that notices when the deployed
site is behind main, so its judgement is worth testing: a check that cannot
report drift is worse than no check, and one that cries drift at a healthy
deployment gets switched off. Nothing here opens a socket; `live()` is the
only part that does, and it is not called.
"""

from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from check_live_site import (  # noqa: E402
    candidate_paths, compare, local_app, outcome, route_paths,
)


def drift(path, here, there):
    verdict = compare(path, outcome(*here), outcome(*there))
    return verdict["drift"] if verdict else None


# (name, here, live, expected verdict)
CASES = [
    ("a page this commit added is not deployed", (200, None), (404, None), "missing"),
    ("a page this commit added is a server error there", (200, None), (502, None), "missing"),
    ("a redirect this commit added is served directly", (301, "/algorithms"), (200, None), "redirect"),
    ("a redirect points somewhere else there", (301, "/algorithms"), (301, "/elsewhere"), "redirect"),
    ("a page this commit dropped is still deployed", (404, None), (200, None), "removed"),
    ("both serve the page", (200, None), (200, None), None),
    ("both redirect to the same place", (301, "/algorithms"), (301, "/algorithms"), None),
    ("both are absent", (404, None), (404, None), None),
    # /health needs a database; this run has none, and that is not drift.
    ("an endpoint whose backend is absent here", (503, None), (200, None), None),
]


@pytest.mark.parametrize("name,here,there,expected",
                         CASES, ids=[row[0].replace(" ", "-") for row in CASES])
def test_each_outcome_gets_the_right_verdict(name, here, there, expected):
    assert drift("/path", here, there) == expected


def test_a_redirect_is_compared_by_path_so_the_origin_does_not_matter():
    """The live origin answers with an absolute Location; this commit a relative one."""
    assert drift("/pollard-rho", (301, "/algorithms"),
                 (301, "https://ecc-challenges.com/algorithms")) is None


@pytest.fixture(scope="module")
def paths():
    from starlette.testclient import TestClient

    app = local_app()
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        return candidate_paths(app, client)


def test_the_path_list_covers_the_public_pages(paths):
    for path in ("/", "/status", "/leaderboard", "/algorithms", "/help", "/docs",
                 "/install", "/sitemap.xml", "/robots.txt", "/health"):
        assert path in paths, path


def test_the_route_walk_descends_into_included_routers():
    """A flat pass over app.routes finds none of these.

    This FastAPI hides an included router's routes behind one opaque route, so
    /install and the three aliases were silently absent until the walk
    recursed. The sitemap does not list them, so nothing else would notice.
    """
    app = local_app()
    found = route_paths(app)
    for path in ("/install", "/download", "/setup", "/get-started", "/help"):
        assert path in found, path


def test_the_path_list_covers_a_redirect_the_sitemap_leaves_out(paths):
    """/pollard-rho is deliberately not advertised, and is exactly the drift seen."""
    assert "/pollard-rho" in paths


def test_every_path_the_sitemap_advertises_is_compared(paths):
    """The sitemap is the site's own claim about itself; none of it goes unchecked."""
    import re
    from urllib.parse import urlsplit

    from starlette.testclient import TestClient

    with TestClient(local_app(), base_url="https://ecc-challenges.com") as client:
        body = client.get("/sitemap.xml").text
    advertised = {urlsplit(url).path for url in re.findall(r"<loc>([^<]+)</loc>", body)}
    assert len(advertised) > 30
    assert not advertised - set(paths)


def test_the_path_list_covers_every_published_challenge(paths):
    from ecc_challenges.catalog import CHALLENGES

    for challenge in CHALLENGES:
        page = f"/{'results' if challenge.solved_in_2009 else 'challenges'}/{challenge.id}"
        assert page in paths, page


def test_the_path_list_keeps_out_what_robots_disallows(paths):
    for path in paths:
        assert not path.startswith(("/dashboard", "/keys", "/auth/", "/v1/", "/v2/")), path


def test_the_path_list_has_no_parameterised_routes(paths):
    assert not [path for path in paths if "{" in path]
