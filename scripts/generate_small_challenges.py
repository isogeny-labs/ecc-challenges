"""Generate fresh small-bit-size ECDLP challenge instances.

Creates new challenge curves in the three Certicom families (Koblitz binary,
random binary, random prime) at bit sizes below the published ECC-Challenges
list, in the same record format as
``src/ecc_challenges/multicurve/instances.json``.

Construction: pick a random field and curve, find a random point, compute its
order by baby-step giant-step inside the Hasse interval, factor the order
(self-contained Pollard rho), and keep the largest prime factor ``n`` with
``n > 4*sqrt(q)`` so ``n`` determines the group order uniquely. The challenge
point is ``Q = k*G`` for a planted secret ``k``; the secret is written to a
separate file that must not be published with the public records.

Usage:
    uv run python scripts/generate_small_challenges.py \
        --kind koblitz --bits 61 --seed 1 --out challenge.json --secrets secrets.json
"""

from __future__ import annotations

import argparse
import json
import secrets as stdsecrets
import sys
from math import isqrt, lcm
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from ecc_challenges.multicurve.curves import (  # noqa: E402
    Instance,
    is_probable_prime,
    polynomial_is_irreducible,
)


# ---------------------------------------------------------------- fields

def random_prime(bits: int, rand) -> int:
    while True:
        p = rand.getrandbits(bits) | (1 << (bits - 1)) | 1
        if is_probable_prime(p):
            return p


def random_irreducible(degree: int, rand) -> int:
    while True:
        poly = rand.getrandbits(degree - 1) << 1 | 1 | (1 << degree)
        if polynomial_is_irreducible(poly):
            return poly


# ------------------------------------------------------------ factoring

def _pollard_rho(n: int, rand) -> int:
    if n % 2 == 0:
        return 2
    while True:
        x, y, c, d = rand.randrange(2, n - 1), 0, rand.randrange(1, n - 1), 1
        y = x
        while d == 1:
            x = (x * x + c) % n
            y = (y * y + c) % n
            y = (y * y + c) % n
            d = _gcd(abs(x - y), n)
        if d != n:
            return d


def _gcd(a: int, b: int) -> int:
    while b:
        a, b = b, a % b
    return a


def factor(n: int, rand) -> dict[int, int]:
    """Full factorization of n (probable-prime leaves)."""
    out: dict[int, int] = {}
    stack = [n]
    while stack:
        m = stack.pop()
        if m == 1:
            continue
        if is_probable_prime(m):
            out[m] = out.get(m, 0) + 1
        else:
            d = _pollard_rho(m, rand)
            stack.extend((d, m // d))
    return out


# ------------------------------------------------------------- points

def random_point(inst_fields, kind: str, rand):
    """Random affine point on y^2=x^3+ax+b (prime) or y^2+xy=x^3+ax^2+b."""
    modulus, a, b, bits = inst_fields
    if kind == "prime":
        p = modulus
        while True:
            x = rand.randrange(p)
            rhs = (x * x * x + a * x + b) % p
            if pow(rhs, (p - 1) // 2, p) != 1:
                continue
            if p % 4 == 3:
                y = pow(rhs, (p + 1) // 4, p)
            else:  # Tonelli-Shanks
                y = _tonelli(rhs, p)
            if rand.getrandbits(1):
                y = (-y) % p
            return (x, y)
    # binary, odd degree: solve y^2 + x*y = c via half-trace
    from ecc_challenges.multicurve.curves import binary_inverse, binary_multiply
    m = bits
    while True:
        x = rand.getrandbits(m)
        if not x:
            continue
        xx = binary_multiply(x, x, modulus)
        c = binary_multiply(xx, x, modulus) ^ binary_multiply(a, xx, modulus) ^ b
        xinv = binary_inverse(x, modulus)
        beta = binary_multiply(c, binary_multiply(xinv, xinv, modulus), modulus)
        t = _half_trace(beta, m, modulus)
        # verify t^2 + t == beta; otherwise x gives no point
        if binary_multiply(t, t, modulus) ^ t != beta:
            continue
        y = binary_multiply(t, x, modulus)
        if rand.getrandbits(1):
            y ^= x
        return (x, y)


def _tonelli(r: int, p: int) -> int:
    q, s = p - 1, 0
    while not q & 1:
        q >>= 1
        s += 1
    z = 2
    while pow(z, (p - 1) // 2, p) != p - 1:
        z += 1
    m, c, t, r_ = s, pow(z, q, p), pow(r, q, p), pow(r, (q + 1) // 2, p)
    while t != 1:
        i, tmp = 1, t * t % p
        while tmp != 1:
            tmp = tmp * tmp % p
            i += 1
        b = pow(c, 1 << (m - i - 1), p)
        m, c, t, r_ = i, b * b % p, t * b * b % p, r_ * b % p
    return r_


def _half_trace(beta: int, m: int, modulus: int) -> int:
    from ecc_challenges.multicurve.curves import binary_multiply
    t = beta
    for _ in range((m - 1) // 2):
        beta = binary_multiply(beta, beta, modulus)
        beta = binary_multiply(beta, beta, modulus)
        t ^= beta
    return t


# ------------------------------------------------------------- order

def point_order(inst: Instance, point, q: int):
    """Order of point via BSGS over the Hasse interval [q+1-2s, q+1+2s]."""
    s = isqrt(q) + 1
    lo, hi = q + 1 - 2 * s, q + 1 + 2 * s
    # baby steps: j*P for j in [0, m]
    m = isqrt(hi - lo + 1) + 1
    baby = {None: 0}
    acc = None
    for j in range(1, m + 1):
        acc = inst.add(acc, point)
        baby.setdefault(acc, j)
    # giant steps: (lo + i*m)*P, look for lo*P + i*m*P == j*P
    giant = inst.mul(m, point)
    cur = inst.mul(lo, point)
    for i in range(m + 2):
        if cur in baby:
            k = lo + i * m - baby[cur]
            if k > 0 and inst.mul(k, point) is None:
                # reduce to exact order
                for p_, e in factor(k, _RAND).items():
                    for _ in range(e):
                        if k % p_ == 0 and inst.mul(k // p_, point) is None:
                            k //= p_
                return k
        cur = inst.add(cur, giant)
    raise RuntimeError("BSGS failed to find point order")


_RAND = stdsecrets.SystemRandom()


def koblitz_group_order(a: int, m: int) -> int:
    """#E(GF(2^m)) for y^2+xy=x^3+a*x^2+1 via the Lucas trace sequence."""
    t1 = 1 if a else -1
    t0, t = 2, t1
    for _ in range(m - 1):
        t0, t = t, t1 * t - 2 * t0
    return (1 << m) + 1 - t


# ------------------------------------------------------------ generate

def generate(kind: str, bits: int, seed: int, min_n_bits: int) -> tuple[Instance, int]:
    rand = stdsecrets.SystemRandom()  # field/curve choice
    det = __import__("random").Random(f"{seed}:{kind}:{bits}")  # deterministic ids
    if kind == "binary" and bits % 2 == 0:
        raise ValueError("binary/Koblitz generation requires odd degree (half-trace)")
    min_n = max(4 * isqrt(1 << bits) + 1, 1 << (min_n_bits - 1))
    while True:
        if kind == "prime":
            modulus = random_prime(bits, rand)
            a, b = rand.randrange(modulus), rand.randrange(modulus)
            if (4 * a**3 + 27 * b * b) % modulus == 0:
                continue
        else:
            modulus = random_irreducible(bits, rand)
            a = rand.getrandbits(1) if kind == "koblitz" else rand.getrandbits(bits)
            b = 1 if kind == "koblitz" else (rand.getrandbits(bits) or 1)
        q = modulus if kind == "prime" else 1 << bits
        fk = "prime" if kind == "prime" else "binary"
        if kind == "koblitz":
            # #E depends only on (a, m), not on the irreducible polynomial:
            # retrying a new modulus can never help, so fail fast.
            tried = []
            for aa in sorted((0, 1), key=lambda _: rand.getrandbits(1)):
                E = koblitz_group_order(aa, bits)
                n = max(factor(E, rand))
                tried.append((aa, E, n))
                if n > min_n and is_probable_prime(n) and E % n == 0:
                    a = aa
                    break
            else:
                raise SystemExit(
                    f"koblitz-{bits}: no usable curve: "
                    + "; ".join(f"a={aa} #E={E} max_prime_factor={n}" for aa, E, n in tried))
            h = E // n
            # E is known, so G = (E/n)*P has order n whenever it is not O:
            # no BSGS needed, just one scalar multiplication per candidate.
            for _attempt in range(64):
                P = random_point((modulus, a, b, bits), fk, rand)
                tmp = Instance(id="tmp", field_kind=fk, bits=bits, modulus=modulus,
                               a=a, b=b, n=2, h=1, G=P, Q=P)
                G = tmp.mul(h, P)
                if G is not None:
                    break
            else:
                raise RuntimeError("no point of order n found")
            k = rand.randrange(2, n)
            Q = tmp.mul(k, G)
            cid = f"gen-ko{bits}-{det.getrandbits(24):06x}"
            inst = Instance(id=cid, field_kind="binary", bits=bits, modulus=modulus,
                            a=a, b=b, n=n, h=h, G=G, Q=Q)
            inst.validate()
            return inst, k
        # group order first: one point order usually pins #E uniquely
        s = 2 * isqrt(q) + 2
        lo, hi = q + 1 - s, q + 1 + s
        E = 0
        orders = []
        for _ in range(4):
            P = random_point((modulus, a, b, bits), fk, rand)
            tmp = Instance(id="tmp", field_kind=fk, bits=bits, modulus=modulus,
                           a=a, b=b, n=2, h=1, G=P, Q=P)
            M = point_order(tmp, P, q)
            orders.append((M, P, tmp))
            L = lcm(*[o for o, _, _ in orders])
            mult = [L * t for t in range(lo // L, hi // L + 2) if lo <= L * t <= hi]
            if len(mult) == 1:
                E = mult[0]
                break
        if not E:
            continue
        n = max(factor(E, rand))
        if n <= min_n or not is_probable_prime(n) or E % n:
            continue  # smooth group: new field, don't burn attempts here
        h = E // n
        # G = h*P has order n whenever it is not O (n is prime)
        G = None
        for M, P, tmp in orders:
            G = tmp.mul(h, P)
            if G is not None:
                break
        else:
            for _attempt in range(64):
                P = random_point((modulus, a, b, bits), fk, rand)
                tmp = Instance(id="tmp", field_kind=fk, bits=bits, modulus=modulus,
                               a=a, b=b, n=2, h=1, G=P, Q=P)
                G = tmp.mul(h, P)
                if G is not None:
                    break
            else:
                continue
        k = rand.randrange(2, n)
        Q = tmp.mul(k, G)
        cid = f"gen-{kind[:2]}{bits}-{det.getrandbits(24):06x}"
        inst = Instance(id=cid, field_kind=fk, bits=bits, modulus=modulus,
                        a=a, b=b, n=n, h=h, G=G, Q=Q)
        inst.validate()
        return inst, k


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--kind", choices=("koblitz", "binary", "prime"), required=True)
    ap.add_argument("--bits", type=int, required=True)
    ap.add_argument("--count", type=int, default=1)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--out", type=Path, help="public records JSON (append-merge)")
    ap.add_argument("--secrets", type=Path, help="planted secrets JSON (keep private)")
    ap.add_argument("--min-n-bits", type=int, default=None,
                    help="minimum subgroup order bits (default: bits - 4)")
    args = ap.parse_args()
    if args.min_n_bits is None:
        args.min_n_bits = args.bits - 4

    public, private = [], []
    for i in range(args.count):
        inst, k = generate(args.kind, args.bits, args.seed + i, args.min_n_bits)
        rec = inst.public()
        public.append(rec)
        private.append({"id": inst.id, "secret_k": hex(k)})
        print(f"{inst.id}: kind={inst.field_kind} bits={inst.bits} "
              f"n_bits={inst.n.bit_length()} h={inst.h} sha256={inst.instance_sha256[:16]}…",
              file=sys.stderr)

    if args.out:
        existing = json.loads(args.out.read_text()) if args.out.exists() else []
        args.out.write_text(json.dumps(existing + public, indent=2, sort_keys=True) + "\n")
    else:
        print(json.dumps(public, indent=2, sort_keys=True))
    if args.secrets:
        existing = json.loads(args.secrets.read_text()) if args.secrets.exists() else []
        args.secrets.write_text(json.dumps(existing + private, indent=2) + "\n")


if __name__ == "__main__":
    main()
