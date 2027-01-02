"""The public site's shape: what a crawler is told, and what it finds there.

A sitemap that lists a page the site does not serve is worse than no sitemap,
so these tests follow every URL it advertises rather than counting them.
"""

from __future__ import annotations

import xml.etree.ElementTree as ElementTree

from fastapi.testclient import TestClient
import pytest

from ecc_challenges.catalog import CHALLENGES
from ecc_challenges.pages import DOCUMENTS
from test_catalog import application

SITEMAP_NS = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
PRIVATE = ("/dashboard", "/keys", "/auth", "/v1/", "/v2/")


@pytest.fixture(scope="module")
def client():
    with TestClient(application(), base_url="https://ecc-challenges.com") as ready:
        yield ready


def locations(client) -> list[str]:
    response = client.get("/sitemap.xml")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/xml")
    root = ElementTree.fromstring(response.text)
    assert root.tag == f"{SITEMAP_NS}urlset"
    return [element.text for element in root.iter(f"{SITEMAP_NS}loc")]


def test_the_sitemap_lists_every_challenge_and_document_once(client):
    paths = [url.removeprefix("https://ecc-challenges.com") for url in locations(client)]
    assert len(paths) == len(set(paths)), "a duplicate entry teaches a crawler nothing"
    for challenge in CHALLENGES:
        expected = f"/{'results' if challenge.solved_in_2009 else 'challenges'}/{challenge.id}"
        assert expected in paths, f"{challenge.id} is published but not advertised"
    for slug in DOCUMENTS:
        assert f"/docs/{slug}" in paths
    for path in ("/", "/status", "/leaderboard", "/algorithms", "/help", "/docs"):
        assert path in paths


def test_every_advertised_page_is_served(client):
    """Following the sitemap is how this stays true as pages move."""
    for url in locations(client):
        path = url.removeprefix("https://ecc-challenges.com")
        assert client.get(path).status_code == 200, f"the sitemap advertises {path}"


def test_the_sitemap_keeps_private_paths_out(client):
    for url in locations(client):
        assert not any(part in url for part in PRIVATE), url


def test_robots_points_at_the_sitemap_and_still_excludes_the_private_paths(client):
    robots = client.get("/robots.txt")
    assert robots.status_code == 200
    assert "Sitemap: https://ecc-challenges.com/sitemap.xml" in robots.text
    for part in ("/dashboard", "/keys", "/auth/", "/v1/", "/v2/"):
        assert f"Disallow: {part}" in robots.text


@pytest.mark.parametrize("path", ["/", "/status", "/leaderboard", "/algorithms", "/help",
                                  "/docs", "/docs/contributing", "/challenges/eccp-131",
                                  "/results/ecc2k-95"])
def test_a_page_names_one_canonical_url_without_the_query_string(client, path):
    """Shared links carry tracking and campaign parameters; the page a crawler
    indexes should be the one address, not one address per parameter."""
    page = client.get(path + "?campaign=eccp-131&utm_source=test")
    assert page.status_code == 200
    canonical = f'<link rel="canonical" href="https://ecc-challenges.com{path}">'
    assert canonical in page.text, f"{path} does not name its canonical URL"


def test_the_api_schema_is_not_published(client):
    """`docs_url=None` and `redoc_url=None` do not withhold the schema.

    FastAPI serves it separately at its default `openapi_url`, so disabling
    only the two documentation UIs still publishes every mounted path and
    path parameter to anyone, unauthenticated -- including the v2 multi-curve
    routes, which are mounted whenever a canary key exists. Nothing consumes
    the schema, so it stays off.
    """
    for path in ("/openapi.json", "/docs/oauth2-redirect", "/redoc"):
        assert client.get(path).status_code != 200, f"{path} must not be served"
