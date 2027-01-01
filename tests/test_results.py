"""Public result pages must resolve every solved link without a live database."""

from collections import Counter
from contextlib import contextmanager
import re

from fastapi.testclient import TestClient
import pytest

from ecc_challenges.catalog import CHALLENGES
from ecc_challenges.results import PUBLISHED_RESULTS, published_result
from test_catalog import application


SOLVED = {challenge.id for challenge in CHALLENGES if challenge.solved_in_2009}


class UnavailableDB:
    @contextmanager
    def connection(self):
        raise RuntimeError("database is offline")
        yield  # pragma: no cover


@pytest.mark.parametrize("campaign", sorted(SOLVED))
def test_published_result_is_public_and_complete_without_database(campaign):
    with TestClient(application(db=UnavailableDB()), base_url="https://ecc-challenges.com") as client:
        response = client.get(f"/results/{campaign}")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "default-src 'none'" in response.headers["content-security-policy"]
    assert response.headers["cache-control"].startswith("private,")
    result = published_result(campaign)
    assert f"<h1>{result['challenge']['name']}</h1>" in response.text
    assert f'id="scalar-hex">{result["scalar_hex"]}</code>' in response.text
    assert f'id="scalar-decimal">{result["scalar_decimal"]}</code>' in response.text
    assert f'href="{result["source_url"]}"' in response.text
    assert f'datetime="{result["solved_on"]}"' in response.text
    assert 'href="/status"' in response.text
    for value in result["instance"]["Q"] + result["instance"]["G"]:
        assert f"<code>{value}</code>" in response.text


# The two catalogue pages carry the same rule -- only a solved challenge links
# to a published result -- in their own markup. /status lists every challenge
# in a table and links each solved one twice, from its name and from its status
# tag; / lists them as the ladder's rungs, where a solved challenge is one rung
# linking the result. The counts are per page for that reason, and each page's
# name link has its own class.
CATALOG_PAGES = {
    "/": (1, r'class="rung is-solved[^"]*" href="/results/([^"]+)"'),
    "/status": (2, r'class="name" href="/results/([^"]+)"'),
}


@pytest.mark.parametrize("offline", [False, True])
def test_only_solved_challenges_link_to_results_on_both_catalog_pages(offline):
    assert set(PUBLISHED_RESULTS) == SOLVED
    app = application(db=UnavailableDB() if offline else None)
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        for path, (per_challenge, name_link) in CATALOG_PAGES.items():
            response = client.get(path)
            assert response.status_code == 200
            links = re.findall(r'href="/results/([^"]+)"', response.text)
            assert set(links) == SOLVED
            assert len(links) == per_challenge * len(SOLVED)
            assert set(Counter(links).values()) == {per_challenge}
            names = re.findall(name_link, response.text)
            assert len(names) == len(SOLVED)
            assert set(names) == SOLVED
            for campaign in names:
                result = client.get(f"/results/{campaign}")
                assert result.status_code == 200
                assert published_result(campaign)["scalar_hex"] in result.text
                assert published_result(campaign)["scalar_decimal"] in result.text


@pytest.mark.parametrize("campaign", ["ecc2k-130", "eccp-359", "not-a-challenge"])
def test_missing_and_unsolved_results_use_existing_404_page(campaign):
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        response = client.get(f"/results/{campaign}")
    assert response.status_code == 404
    assert "Page not found" in response.text
    assert "scalar-hex" not in response.text


def test_source_decimal_and_parameter_normalization_are_preserved():
    # Section 6.1.10 prints this scalar in decimal, unlike the other nine.
    assert published_result("eccp-109")["scalar_decimal"] == "281183840311601949668207954530684"
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        assert "reduced modulo p" in client.get("/results/eccp-89").text
        assert "97-bit challenge" in client.get("/results/ecc2k-95").text


def test_solved_challenges_show_a_complete_search_instead_of_live_progress(monkeypatch):
    """Certicom's solved list closes a challenge: 100%, never this gateway's test-run estimate."""
    from itsdangerous import TimestampSigner
    import base64
    import json

    from ecc_challenges.service import Service

    monkeypatch.setattr(Service, "account_keys", lambda *args: [])
    monkeypatch.setattr(Service, "account_runs", lambda *args, **kwargs: None)
    session = TimestampSigner("s" * 48).sign(base64.b64encode(json.dumps(
        {"github_id": 1, "login": "test", "csrf": "test"}).encode())).decode()
    with TestClient(application(multicurve_enabled=True), base_url="https://ecc-challenges.com") as client:
        # /status: the table row of a solved challenge is complete, and no
        # other row claims a finished bar.
        table = re.search(r'<table class="challenge-status[^"]*">(.*?)</table>',
                          client.get("/status").text, re.S).group(1)
        rows = re.findall(r'<tr class="(solved|open|not-started)">(.*?)</tr>', table, re.S)
        solved = [html for state, html in rows if state == "solved"]
        assert len(solved) == len(SOLVED)
        assert len(rows) == len(CHALLENGES)
        for html in solved:
            assert '<span class="pct done">' in html and ">Done</span>" in html
            assert 'class="bar mini done"' in html and 'style="width:100%"' in html
            assert "operations</small>" not in html and "public uploads only" not in html
        assert any("Solved 16 December 1997" in html and "by Robert J. Harley" in html for html in solved)
        assert all('bar mini done' not in html for state, html in rows if state != "solved")

        # /: the same rule on the ladder, which has no table. Every challenge
        # is a rung; a solved one is marked done and carries the year it fell,
        # never a live figure from this gateway's test runs.
        home = client.get("/").text
        rungs = re.findall(r'<a class="rung ([^"]*)" href="(/[a-z]+)/([a-z0-9-]+)">(.*?)</a>',
                           home, re.S)
        assert len(rungs) == len(CHALLENGES)
        done = {campaign: html for classes, section, campaign, html in rungs
                if "is-solved" in classes and section == "/results"}
        assert set(done) == SOLVED
        assert {campaign for classes, _, campaign, _ in rungs if "is-solved" not in classes} == (
            {challenge.id for challenge in CHALLENGES} - SOLVED)
        assert all("tone-done" in classes for classes, _, campaign, _ in rungs
                   if campaign in SOLVED)
        assert '<span class="rung-state">1997</span>' in done["ecc2-79"]
        page = client.get("/challenges/ecc2-79").text
        assert "<dt>Progress</dt><dd><span class=\"progress-primary\">100%</span>" in page
        assert "Already solved" in page and 'href="/results/ecc2-79"' in page
        for live in ("Collision odds", "Archived points", "batches awaiting checks", "Join the search",
                     "does not yet fold in"):
            assert live not in page, live
        open_page = client.get("/challenges/eccp-131").text
        assert "Already solved" not in open_page and "Collision odds" in open_page
        client.cookies.set("ecc_session", session)
        dashboard = client.get("/dashboard?campaign=ecc2-79").text
        progress = dashboard.split('aria-labelledby="challenge-progress"', 1)[1].split("</section>", 1)[0]
        assert '<span class="progress-primary">100%</span>' in progress
        assert "Solved 16 December 1997" in progress and 'href="/results/ecc2-79"' in progress
        assert "Already solved" in progress and "expected operations" not in progress
        assert '<optgroup label="Open challenges">' in dashboard
        assert '<optgroup label="Solved by 2004, test runs only">' in dashboard
