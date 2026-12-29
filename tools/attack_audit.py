#!/usr/bin/env python3
"""Check, from the pinned curve parameters, which non-generic attacks apply.

The /algorithms page claims that a square-root search is the best known attack
on all 24 Certicom challenges.  Three of the structural escapes from that bound
are decidable from the published parameters alone, so this script decides them
rather than asserting them:

* **Anomalous curves.**  If #E(F_q) = q the discrete logarithm falls to the
  Smart / Satoh-Araki / Semaev p-adic attack in O(log q) operations.
* **Supersingular curves and small embedding degree.**  The MOV / Frey-Ruck
  pairing sends the problem into F_{q^k}*, where index calculus is
  subexponential.  The transfer is only useful when the embedding degree k,
  the least k with q^k = 1 (mod n), is small.  The script searches k up to a
  bound and reports the bound when none is found.
* **Weil descent.**  GHS-style descent over F_{2^m} needs a proper subfield,
  that is a composite extension degree m.

Run:  python3 tools/attack_audit.py [--max-k 1048576] [--json] [--write]

``--write`` stores the rows in src/ecc_challenges/attack_audit.json, which the
"Choosing an attack" and "The Certicom frontier" sections of /algorithms render.
The search for the embedding degree takes a few seconds, so the page reads the
stored result rather than recomputing it per request;
tests/test_attack_audit.py recomputes it at a small bound on every test run.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ecc_challenges.catalog import CHALLENGES  # noqa: E402
from ecc_challenges.multicurve.instances import get_instance  # noqa: E402

DEFAULT_MAX_K = 1 << 20


def _is_prime(value: int) -> bool:
    if value < 2:
        return False
    if value % 2 == 0:
        return value == 2
    factor = 3
    while factor * factor <= value:
        if value % factor == 0:
            return False
        factor += 2
    return True


def embedding_degree(q: int, n: int, max_k: int) -> int | None:
    """Least k <= max_k with q^k = 1 (mod n), or None when there is none."""
    power = q % n
    for k in range(1, max_k + 1):
        if power == 1:
            return k
        power = power * q % n
    return None


def audit(challenge, max_k: int = DEFAULT_MAX_K) -> dict:
    instance = get_instance(challenge.id).public()
    binary = instance["field_kind"] == "binary"
    degree = instance["bits"] if binary else 1
    q = (1 << degree) if binary else int(instance["modulus"], 16)
    n = int(instance["n"], 16)
    order = instance["h"] * n
    trace = q + 1 - order
    characteristic = 2 if binary else q
    return {
        "id": challenge.id,
        "binary": binary,
        "field": f"GF(2^{degree})" if binary else f"GF(p), {q.bit_length()}-bit p",
        "field_bits": q.bit_length(),
        "extension_degree": degree,
        "extension_degree_prime": _is_prime(degree) if binary else None,
        "group_bits": n.bit_length(),
        "cofactor": instance["h"],
        "subgroup_order_prime": _is_prime(n) if n.bit_length() <= 64 else "assumed (published)",
        "anomalous": order == q,
        "supersingular": trace % characteristic == 0,
        "embedding_degree": embedding_degree(q, n, max_k),
        "embedding_degree_searched_to": max_k,
        "weil_descent_subfield": binary and not _is_prime(degree),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--max-k", type=int, default=DEFAULT_MAX_K,
                        help="search the embedding degree up to this bound (default 2^20)")
    parser.add_argument("--json", action="store_true", help="print the rows as JSON")
    parser.add_argument("--write", action="store_true",
                        help="store the result in src/ecc_challenges/attack_audit.json")
    args = parser.parse_args()

    rows = [audit(challenge, args.max_k) for challenge in CHALLENGES]
    if args.write:
        target = (Path(__file__).resolve().parent.parent
                  / "src/ecc_challenges/attack_audit.json")
        target.write_text(json.dumps({"embedding_degree_searched_to": args.max_k,
                                      "rows": rows}, indent=2) + "\n", encoding="utf-8")
        print(f"wrote {target.relative_to(Path.cwd()) if target.is_relative_to(Path.cwd()) else target}")
    if args.json:
        print(json.dumps(rows, indent=2))
        return 0

    header = f"{'challenge':<12}{'field':<22}{'n bits':>7}{'h':>3}  {'anom':<5}{'ss':<4}{'k':<12}descent"
    print(header)
    print("-" * len(header))
    for row in rows:
        k = row["embedding_degree"]
        k_text = str(k) if k is not None else f"> {row['embedding_degree_searched_to']:,}"
        print(f"{row['id']:<12}{row['field']:<22}{row['group_bits']:>7}{row['cofactor']:>3}  "
              f"{'YES' if row['anomalous'] else 'no':<5}{'YES' if row['supersingular'] else 'no':<4}"
              f"{k_text:<12}{'YES' if row['weil_descent_subfield'] else 'no'}")

    exposed = [row["id"] for row in rows
               if row["anomalous"] or row["supersingular"] or row["weil_descent_subfield"]
               or (row["embedding_degree"] is not None)]
    print()
    print(f"{len(rows)} challenges audited; structurally exposed: {exposed or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
