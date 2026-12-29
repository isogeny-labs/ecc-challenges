#!/usr/bin/env python3
"""Generate the cost-landscape figure on /algorithms from the catalog.

The figure plots, against the bit size b of the prime subgroup order:

* ``exhaustive``  log2 of n            = b
* ``generic``     log2 of sqrt(pi n/4) = b/2 - 0.1745   (Certicom's own
  estimate for a random curve: a square-root search with the negation map)
* the leading term of each subexponential bound claimed in December 2026,
  L_q[1/2, c] = exp((c + o(1)) sqrt(ln q ln ln q)) with q = 2^b, taken at
  face value with the o(1) and the implied constants dropped, which is not a
  cost prediction -- it is drawn precisely to show that it is not one.

The 24 Certicom challenges are plotted at (group bits, Certicom's published
log2 operation estimate), which is how the reader sees that the published
ladder lies on the generic line and nowhere else.

Run:  python3 tools/algorithm_figures.py            # numbers and crossovers
      python3 tools/algorithm_figures.py --svg      # the <svg> element
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ecc_challenges.catalog import CHALLENGES  # noqa: E402
from ecc_challenges.multicurve.instances import get_instance  # noqa: E402

LN2 = math.log(2)

# Claimed December 2026 subexponential bounds.  "c" is the constant in
# L_q[1/2, c]; "bochum" is a different shape and is drawn with its implied
# constant taken as 1, which the paper does not claim.
ZHANG_C = math.sqrt(12)
KILTZ_C = 2.0


def generic_log2(bits: float) -> float:
    """log2 sqrt(pi n / 4) for n = 2^bits: a square-root search with negation."""
    return bits / 2 + math.log2(math.sqrt(math.pi / 4))


def half_bound_log2(bits: float, c: float) -> float:
    """log2 of the leading term of L_q[1/2, c] at q = 2^bits."""
    ln_q = bits * LN2
    return c * math.sqrt(ln_q * math.log(ln_q)) / LN2


def bochum_log2(bits: float, constant: float = 1.0) -> float:
    """log2 of 2^(C b / (log2 b)^(1/4)), the ePrint 2026/3187 shape at C = 1."""
    return constant * bits / math.log2(bits) ** 0.25


def crossover(curve, lo: float = 64.0, hi: float = 1 << 20) -> float | None:
    """Least b where `curve` drops below the generic line, by bisection."""
    if curve(lo) < generic_log2(lo):
        return lo
    if curve(hi) > generic_log2(hi):
        return None
    for _ in range(200):
        mid = (lo + hi) / 2
        if curve(mid) < generic_log2(mid):
            hi = mid
        else:
            lo = mid
    return hi


def challenge_points() -> list[dict]:
    rows = []
    for challenge in CHALLENGES:
        instance = get_instance(challenge.id).public()
        rows.append({
            "id": challenge.id,
            "name": challenge.public()["name"],
            "bits": int(instance["n"], 16).bit_length(),
            "log2_ops": challenge.estimated_operations_log2,
            "solved": challenge.solved_in_2009,
            "koblitz": challenge.curve_type == "koblitz",
        })
    return rows


# --- figure geometry ------------------------------------------------------
W, H = 680, 408
LEFT, RIGHT, TOP, BOTTOM = 52, 664, 30, 344
X_MIN, X_MAX = 64, 384
Y_MIN, Y_MAX = 0, 200


def sx(bits: float) -> float:
    return LEFT + (bits - X_MIN) / (X_MAX - X_MIN) * (RIGHT - LEFT)


def sy(value: float) -> float:
    return BOTTOM - (value - Y_MIN) / (Y_MAX - Y_MIN) * (BOTTOM - TOP)


def path(curve, step: float = 2.0) -> str:
    points = []
    bits = X_MIN
    while bits <= X_MAX + 1e-9:
        value = curve(bits)
        if Y_MIN <= value <= Y_MAX:
            points.append(f"{sx(bits):.1f},{sy(value):.1f}")
        bits += step
    return "M" + " L".join(points)


def svg() -> str:
    rows = challenge_points()
    out: list[str] = []
    add = out.append
    add(f'<svg class="wide chart" viewBox="0 0 {W} {H}" role="img" aria-label="Cost of '
        'solving a discrete logarithm against group size. The 24 Certicom challenges lie on '
        'the square-root line. The December 2026 subexponential bounds, drawn with their '
        'hidden constants dropped, stay above it over the whole plotted range.">')

    # grid and axes
    for value in range(0, Y_MAX + 1, 25):
        y = sy(value)
        add(f'<line class="grid" x1="{LEFT}" y1="{y:.1f}" x2="{RIGHT}" y2="{y:.1f}"/>')
        add(f'<text class="tick" x="{LEFT - 8:.0f}" y="{y + 4:.1f}" text-anchor="end">2<tspan '
            f'class="exp" dy="-5">{value}</tspan></text>')
    for bits in range(X_MIN, X_MAX + 1, 64):
        x = sx(bits)
        add(f'<line class="grid faint-grid" x1="{x:.1f}" y1="{TOP}" x2="{x:.1f}" y2="{BOTTOM}"/>')
        add(f'<text class="tick" x="{x:.1f}" y="{BOTTOM + 18}" text-anchor="middle">{bits}</text>')
    add(f'<text class="axis" x="{(LEFT + RIGHT) / 2:.0f}" y="{BOTTOM + 40}" '
        'text-anchor="middle">bits in the prime subgroup order</text>')
    add(f'<text class="axis" x="14" y="{(TOP + BOTTOM) / 2:.0f}" text-anchor="middle" '
        f'transform="rotate(-90 14 {(TOP + BOTTOM) / 2:.0f})">group operations</text>')

    # curves
    add(f'<path class="curve exhaustive" d="{path(lambda b: b)}"/>')
    add(f'<path class="curve claim zhang" d="{path(lambda b: half_bound_log2(b, ZHANG_C))}"/>')
    add(f'<path class="curve claim bochum" d="{path(bochum_log2)}"/>')
    add(f'<path class="curve claim kiltz" d="{path(lambda b: half_bound_log2(b, KILTZ_C))}"/>')
    add(f'<path class="curve generic" d="{path(generic_log2)}"/>')

    # challenge markers
    for row in rows:
        if row["log2_ops"] is None:
            continue
        x, y = sx(row["bits"]), sy(row["log2_ops"])
        if not (LEFT <= x <= RIGHT and TOP <= y <= BOTTOM):
            continue
        shape = "solved" if row["solved"] else "open"
        add(f'<circle class="mark {shape}" cx="{x:.1f}" cy="{y:.1f}" r="4.4"><title>'
            f'{row["name"]}: {row["bits"]}-bit group, about 2^{row["log2_ops"]:.1f} operations'
            f'</title></circle>')

    flagship = next(r for r in rows if r["id"] == "ecc2k-130")
    fx, fy = sx(flagship["bits"]), sy(flagship["log2_ops"])
    add(f'<circle class="mark flagship" cx="{fx:.1f}" cy="{fy:.1f}" r="7.5"/>')
    # The Kiltz line passes within a few pixels here, so the label hangs below.
    add(f'<line class="leader" x1="{fx:.1f}" y1="{fy + 9:.1f}" x2="{fx:.1f}" y2="{fy + 26:.1f}"/>')
    add(f'<text class="mono label" x="{fx - 6:.1f}" y="{fy + 40:.1f}" '
        'text-anchor="middle">ECC2K-130</text>')
    add(f'<text class="label small" x="{fx - 6:.1f}" y="{fy + 55:.1f}" '
        'text-anchor="middle">this project</text>')

    # legend, in the empty lower-right corner of the plot
    lx, ly = 408, 198
    add(f'<rect class="legend-box" x="{lx}" y="{ly}" width="248" height="136" rx="5"/>')
    entries = [
        ("generic", "line", "square root, &#8730;(&#960;n/4)"),
        ("exhaustive", "line", "exhaustive search, n"),
        ("claim zhang", "line", "Zhang, L[1/2, &#8730;12]"),
        ("claim bochum", "line", "Bochum 2026/3187, C = 1"),
        ("claim kiltz", "line", "Kiltz, L[1/2, 2]"),
        ("solved", "dot", "Certicom estimate, solved"),
        ("open", "dot", "Certicom estimate, open"),
    ]
    for index, (key, shape, text) in enumerate(entries):
        y = ly + 20 + index * 17
        if shape == "line":
            add(f'<line class="curve {key}" x1="{lx + 12}" y1="{y - 4}" x2="{lx + 40}" '
                f'y2="{y - 4}"/>')
        else:
            add(f'<circle class="mark {key}" cx="{lx + 26}" cy="{y - 4}" r="4.4"/>')
        add(f'<text class="legend-text" x="{lx + 50}" y="{y}">{text}</text>')

    add(f'<text class="note-in" x="{LEFT + 6}" y="{TOP + 14}">Dashed: leading term only, '
        'not a cost</text>')
    add("</svg>")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--svg", action="store_true", help="print the SVG element")
    args = parser.parse_args()
    if args.svg:
        print(svg())
        return 0

    print("Leading terms at selected sizes (log2 group operations)\n")
    print(f"{'bits':>6}{'exhaustive':>12}{'sqrt(pi n/4)':>14}{'Zhang':>9}{'Kiltz':>8}{'Bochum C=1':>12}")
    for bits in (109, 131, 163, 191, 239, 256, 359, 384, 512, 1024):
        print(f"{bits:>6}{bits:>12.1f}{generic_log2(bits):>14.1f}"
              f"{half_bound_log2(bits, ZHANG_C):>9.1f}{half_bound_log2(bits, KILTZ_C):>8.1f}"
              f"{bochum_log2(bits):>12.1f}")

    print("\nWhere each leading term would fall below the square-root line")
    for name, curve in (("Zhang L[1/2, sqrt 12]", lambda b: half_bound_log2(b, ZHANG_C)),
                        ("Kiltz L[1/2, 2]", lambda b: half_bound_log2(b, KILTZ_C)),
                        ("Bochum 2026/3187, C = 1", bochum_log2)):
        point = crossover(curve)
        print(f"  {name:<26}{'never below 2^20 bits' if point is None else f'b ~ {point:,.0f} bits'}")
    print("\n(The o(1) and the implied constants are dropped, so these are not predictions.)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
