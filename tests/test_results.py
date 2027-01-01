"""Public result pages must resolve every solved link without a live database."""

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


HOME_RUNG = re.compile(r'<a class="rung ([^"]+)" href="/(results|challenges)/([^"]+)">(.*?)</a>', re.S)


def home_rungs(text):
    """Every ladder row of the home page: (classes, destination, campaign, inner HTML).

    The home page listed the challenges in the same `<table class="challenge-status">`
    as /status until 2041ee3 ("Simplify the public challenge experience") replaced it;
    it is now a ladder of `<a class="rung ...">` rows. This is the one reader for those
    rows -- test_status_ordering imports it rather than matching them a second way.
    """
    return [(classes.split(), destination, campaign, body)
            for classes, destination, campaign, body in HOME_RUNG.findall(text)]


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


@pytest.mark.parametrize("offline", [False, True])
def test_only_solved_challenges_link_to_results_on_both_catalog_pages(offline):
    """Both catalogues send exactly the solved ten to /results, and nobody else.

    The two surfaces no longer share markup -- /status is still a table, the home
    page is a ladder since 2041ee3 -- but the invariant is the same on each, and
    every link on either must resolve with no database behind it.
    test_status_ordering counts the home rows; what is checked here is *which*
    campaigns they are.
    """
    assert set(PUBLISHED_RESULTS) == SOLVED
    app = application(db=UnavailableDB() if offline else None)
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        home = client.get("/")
        assert home.status_code == 200
        rungs = home_rungs(home.text)
        assert {campaign for classes, _, campaign, _ in rungs if "is-solved" in classes} == SOLVED
        assert {campaign for _, destination, campaign, _ in rungs if destination == "results"} == SOLVED
        home_links = re.findall(r'href="/results/([^"]+)"', home.text)
        assert len(home_links) == len(SOLVED)  # one rung each, and no other link off the ladder
        assert set(home_links) == SOLVED

        status = client.get("/status")
        assert status.status_code == 200
        links = re.findall(r'href="/results/([^"]+)"', status.text)
        assert len(links) == 2 * len(SOLVED)
        assert set(links) == SOLVED
        names = re.findall(r'class="name" href="/results/([^"]+)"', status.text)
        assert len(names) == len(SOLVED)
        assert set(names) == SOLVED

        for campaign in sorted(SOLVED):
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
        table = re.search(r'<table class="challenge-status[^"]*">(.*?)</table>', client.get("/status").text, re.S).group(1)
        rows = re.findall(r'<tr class="(solved|open|not-started)">(.*?)</tr>', table, re.S)
        solved = [html for state, html in rows if state == "solved"]
        assert len(solved) == len(SOLVED)
        for html in solved:
            assert '<span class="pct done">' in html and ">Done</span>" in html
            assert 'class="bar mini done"' in html and 'style="width:100%"' in html
            assert "operations</small>" not in html and "public uploads only" not in html
        assert any("Solved 16 December 1997" in html and "by Robert J. Harley" in html for html in solved)
        assert all('bar mini done' not in html for state, html in rows if state != "solved")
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

    # The home ladder owes the same guarantee in its own markup: a solved rung
    # states the year the challenge closed, never the live state. That only
    # bites where a rung *can* go live, and the multicurve client above gets no
    # snapshot at all (FakeDB does not answer the dp_namespaces query), so read
    # the ladder from a plain client. There ECC2K-130, the one campaign taking
    # uploads, is the positive control: it proves the live state is reachable
    # on this page, so the solved rows not having it means something.
    with TestClient(application(), base_url="https://ecc-challenges.com") as client:
        rungs = home_rungs(client.get("/").text)
    solved_rungs = [(classes, body) for classes, _, campaign, body in rungs if campaign in SOLVED]
    assert len(solved_rungs) == len(SOLVED)
    for classes, body in solved_rungs:
        assert "is-solved" in classes and "tone-done" in classes
        assert "is-open" not in classes and "tone-live" not in classes
        state = re.search(r'<span class="rung-state( live)?">([^<]*)</span>', body)
        assert state.group(1) is None, state.group(0)
        assert re.fullmatch(r"(?:199|200)\d", state.group(2)), state.group(2)
    live = [campaign for classes, _, campaign, body in rungs
            if "tone-live" in classes or '<span class="rung-state live">' in body]
    assert live == ["ecc2k-130"]
