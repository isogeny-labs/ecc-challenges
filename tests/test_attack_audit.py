"""The /algorithms page claims no challenge admits a non-generic attack.

The page renders a stored audit, src/ecc_challenges/attack_audit.json, because
searching the embedding degree to 2^20 on 24 curves takes seconds.  These tests
recompute the audit from the pinned parameters at a small bound on every run, so
the stored file cannot drift from the curves, and so the claim on the page is
checked rather than asserted.
"""

import json
from pathlib import Path
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))

from attack_audit import DEFAULT_MAX_K, audit, embedding_degree  # noqa: E402
from ecc_challenges.app import ATTACK_AUDIT, ATTACK_AUDIT_MAX_K  # noqa: E402
from ecc_challenges.catalog import CHALLENGES  # noqa: E402

STORED = Path(__file__).resolve().parent.parent / "src/ecc_challenges/attack_audit.json"
CHEAP_K = 1000


def test_the_stored_audit_covers_every_challenge_at_the_documented_bound():
    stored = json.loads(STORED.read_text(encoding="utf-8"))
    assert stored["embedding_degree_searched_to"] == DEFAULT_MAX_K == ATTACK_AUDIT_MAX_K
    assert {row["id"] for row in stored["rows"]} == {c.id for c in CHALLENGES}
    assert set(ATTACK_AUDIT) == {c.id for c in CHALLENGES}


@pytest.mark.parametrize("challenge", CHALLENGES, ids=lambda c: c.id)
def test_the_stored_audit_still_matches_the_pinned_curve_parameters(challenge):
    """Recompute from the parameters; only the embedding-degree bound is relaxed."""
    fresh = audit(challenge, CHEAP_K)
    stored = ATTACK_AUDIT[challenge.id]
    for field in ("binary", "field", "extension_degree", "extension_degree_prime",
                  "group_bits", "cofactor", "anomalous", "supersingular",
                  "weil_descent_subfield"):
        assert fresh[field] == stored[field], field
    # A cheap search finding no small k must agree with the stored deeper search.
    assert fresh["embedding_degree"] is None and stored["embedding_degree"] is None


def test_no_challenge_curve_admits_a_known_non_generic_attack():
    """The claim the page makes, over the whole collection."""
    for row in ATTACK_AUDIT.values():
        assert not row["anomalous"], row["id"]
        assert not row["supersingular"], row["id"]
        assert row["embedding_degree"] is None, row["id"]
        assert not row["weil_descent_subfield"], row["id"]


def test_every_binary_field_has_prime_extension_degree():
    """Why Weil descent has no target: GF(2) is the only proper subfield."""
    degrees = {row["extension_degree"] for row in ATTACK_AUDIT.values() if row["binary"]}
    assert degrees == {79, 89, 97, 109, 131, 163, 191, 239, 359}
    assert all(row["extension_degree_prime"] for row in ATTACK_AUDIT.values() if row["binary"])


def test_embedding_degree_finds_a_small_one_when_there_is_a_small_one():
    """A positive control: the search is not merely always returning None."""
    # 2^12 = 4096 = 1 (mod 5), and no smaller power of 2 is, so k = 4 for n = 5.
    assert embedding_degree(2, 5, 100) == 4
    assert embedding_degree(7, 48, 100) == 2
    assert embedding_degree(3, 11, 100) == 5
