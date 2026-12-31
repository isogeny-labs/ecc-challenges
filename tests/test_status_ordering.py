"""The activity table and homepage cards preserve challenge identity."""

import re

from fastapi.testclient import TestClient
import pytest

from ecc_challenges.status import StatusReader
from test_catalog import application
from test_results import UnavailableDB


@pytest.mark.parametrize("mode", ["live", "reversed", "offline"])
def test_status_table_groups_numeric_sizes_without_moving_counts(monkeypatch, mode):
    monkeypatch.delenv("MULTICURVE_ENABLED", raising=False)
    app = application(db=UnavailableDB() if mode == "offline" else None)
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        if mode == "reversed":
            snapshot = client.get("/v1/status").json()
            snapshot["campaigns"].reverse()
            monkeypatch.setattr(StatusReader, "read", lambda self: snapshot)
        response = client.get("/status")
    assert response.status_code == 200
    table = re.search(r'<table class="challenge-status[^"]*">(.*?)</table>', response.text, re.S).group(1)
    headings = re.findall(r'<tbody[^>]*>\s*<tr><th scope="rowgroup"[^>]*>(.*?)</th>', table)
    assert headings == [
        "Unsolved<small>14 challenges, smallest first</small>",
        "Solved<small>10 challenges, closed between 1997 and 2004</small>",
    ]
    # Within each group, curves of the same field size sit together under one heading.
    size_rows = re.findall(r'<tr class="size-row"><th[^>]*>(\d+)-bit field<small>([^<]*)</small>', table)
    assert size_rows[0] == ("131", "ECC2K-130, ECC2-131, ECCp-131")
    assert [int(bits) for bits, _ in size_rows] == [131, 163, 191, 239, 359, 79, 89, 97, 109]
    rows = re.findall(r'<tr class="(solved|open|not-started)">(.*?)</tr>', table, re.S)
    assert len(rows) == 24
    assert [state == "solved" for state, _ in rows] == [False] * 14 + [True] * 10
    sizes = [int(re.search(r'<td class="num[^"]*">(\d+)</td>', html).group(1)) for _, html in rows]
    assert sizes[:14] == [131, 131, 131, 163, 163, 163, 191, 191, 239, 239, 239, 359, 359, 359]
    assert sizes[14:] == [79, 79, 89, 89, 97, 97, 97, 109, 109, 109]
    for state, html in rows:
        destination, campaign = re.search(r'class="name" href="/(results|challenges)/([^"]+)"', html).groups()
        cells = re.findall(r'<td(?: [^>]*)?>(.*?)</td>', html, re.S)
        if state == "solved":
            assert destination == "results"
        elif mode != "offline" and campaign == "ecc2k-130":
            assert destination == "challenges"
            assert state == "open"
            assert '<span class="mono">5.96%</span>' in cells[3]
            assert cells[4] == "2"
        else:
            assert destination == "challenges"
            assert state == "not-started"


@pytest.mark.parametrize("mode", ["live", "reversed", "offline"])
def test_home_rows_keep_all_challenge_links(monkeypatch, mode):
    """The home page lists every challenge once, whatever the snapshot says.

    The list is the ladder rows ("rung"); it was a card grid until the page was
    rebuilt around the search. The invariants are unchanged: 24 links, exactly
    the 10 solved ones pointing at /results, and no challenge listed twice.
    """
    app = application(db=UnavailableDB() if mode == "offline" else None)
    with TestClient(app, base_url="https://ecc-challenges.com") as client:
        if mode == "reversed":
            snapshot = client.get("/v1/status").json()
            snapshot["campaigns"].reverse()
            monkeypatch.setattr(StatusReader, "read", lambda self: snapshot)
        response = client.get("/")
    assert response.status_code == 200
    rows = re.findall(r'<a class="rung ([^"]+)" href="/(results|challenges)/([^"]+)">', response.text)
    assert len(rows) == 24
    assert sum("is-solved" in classes.split() for classes, _, _ in rows) == 10
    assert all(destination == ("results" if "is-solved" in classes.split() else "challenges") for classes, destination, _ in rows)
    assert len({campaign for _, _, campaign in rows}) == 24


def test_curve_families_are_named_in_plain_language():
    from ecc_challenges.catalog import BY_ID

    assert BY_ID["ecc2k-130"].curve_label == "Koblitz curve, binary field"
    assert BY_ID["ecc2-131"].curve_label == "Random curve, binary field"
    assert BY_ID["eccp-131"].curve_label == "Random curve, prime field"
    assert {challenge.curve_type for challenge in BY_ID.values()} == {"koblitz", "binary", "prime"}
