"""Independent arbitrary-width affine arithmetic for public Certicom instances."""
from __future__ import annotations

from dataclasses import dataclass
from functools import cached_property
import hashlib
import json
from math import isqrt

from . import _rust_accel

Point = tuple[int, int] | None

_SQR8 = tuple(sum(((b >> i) & 1) << (2 * i) for i in range(8)) for b in range(256))
_SQR16 = tuple((_SQR8[b >> 8] << 16) | _SQR8[b & 0xFF] for b in range(65536))


def _clmul4(a: int, b: int) -> int:
    """4-bit windowed carryless polynomial product over GF(2)[x]."""
    if not a or not b:
        return 0
    if b > a:
        a, b = b, a
    a2 = a << 1
    a4 = a << 2
    a8 = a << 3
    t3 = a2 ^ a
    t5 = a4 ^ a
    t6 = a4 ^ a2
    t7 = t6 ^ a
    t9 = a8 ^ a
    t10 = a8 ^ a2
    t11 = t10 ^ a
    t12 = a8 ^ a4
    t13 = t12 ^ a
    t14 = t12 ^ a2
    t15 = t14 ^ a
    tab = (0, a, a2, t3, a4, t5, t6, t7, a8, t9, t10, t11, t12, t13, t14, t15)
    shift = (b.bit_length() - 1) & ~3
    out = tab[(b >> shift) & 15]
    while shift:
        shift -= 4
        out = (out << 4) ^ tab[(b >> shift) & 15]
    return out


def _gf2_square_raw(x: int) -> int:
    """Bit-interleaved carryless square over GF(2)[x] with zero byte allocations."""
    out = 0
    shift = 0
    s16 = _SQR16
    while x:
        out |= s16[x & 0xFFFF] << shift
        x >>= 16
        shift += 32
    return out


def polynomial_remainder(value: int, modulus: int) -> int:
    if value < 0 or modulus <= 0:
        raise ValueError("invalid polynomial")
    mod_bits = modulus.bit_length()
    while (val_bits := value.bit_length()) >= mod_bits:
        value ^= modulus << (val_bits - mod_bits)
    return value


def polynomial_gcd(a: int, b: int) -> int:
    while b:
        a, b = b, polynomial_remainder(a, b)
    return a


def binary_multiply(a: int, b: int, modulus: int) -> int:
    bits = modulus.bit_length() - 1
    if bits < 1 or a < 0 or b < 0 or a >> bits or b >> bits:
        raise ValueError("noncanonical field element")
    if not a or not b:
        return 0
    prod = _clmul4(a, b)
    r_poly = modulus ^ (1 << bits)
    if r_poly.bit_count() <= 8:
        mask = (1 << bits) - 1
        shifts = tuple(i for i in range(bits) if (r_poly >> i) & 1)
        while prod >> bits:
            hi = prod >> bits
            prod &= mask
            for s in shifts:
                prod ^= hi << s
        return prod
    return polynomial_remainder(prod, modulus)


def binary_inverse(a: int, modulus: int) -> int:
    if not a:
        raise ZeroDivisionError("zero has no inverse")
    if a < 0 or a.bit_length() >= modulus.bit_length():
        raise ValueError("noncanonical field element")
    u, v, g1, g2 = a, modulus, 1, 0
    while u != 1:
        if not u:
            raise ValueError("element is not invertible")
        shift = u.bit_length() - v.bit_length()
        if shift < 0:
            u, v, g1, g2 = v, u, g2, g1
            shift = -shift
        u ^= v << shift
        g1 ^= g2 << shift
    return polynomial_remainder(g1, modulus)


def polynomial_is_irreducible(modulus: int) -> bool:
    degree = modulus.bit_length() - 1
    if degree == 1:
        return True
    if degree < 1 or not modulus & 1:
        return False
    factors, left, divisor = set(), degree, 2
    while divisor * divisor <= left:
        if left % divisor == 0:
            factors.add(divisor)
            while left % divisor == 0:
                left //= divisor
        divisor += 1
    if left > 1:
        factors.add(left)
    checks = {degree // factor for factor in factors}
    r_poly = modulus ^ (1 << degree)
    if r_poly.bit_count() <= 8:
        mask = (1 << degree) - 1
        shifts = tuple(i for i in range(degree) if (r_poly >> i) & 1)

        def sqr_mod(x: int) -> int:
            c = _gf2_square_raw(x)
            while c >> degree:
                hi = c >> degree
                c &= mask
                for s in shifts:
                    c ^= hi << s
            return c
    else:
        def sqr_mod(x: int) -> int:
            return polynomial_remainder(_gf2_square_raw(x), modulus)

    value = 2
    for power in range(1, degree + 1):
        value = sqr_mod(value)
        if power in checks and polynomial_gcd(value ^ 2, modulus) != 1:
            return False
    return value == 2


def is_probable_prime(value: int) -> bool:
    """Fixed Miller-Rabin checks; this is not a primality certificate."""
    bases = (2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37)
    if value < 2:
        return False
    for base in bases:
        if value % base == 0:
            return value == base
    odd, twos = value - 1, 0
    while not odd & 1:
        odd >>= 1
        twos += 1
    for base in bases:
        power = pow(base, odd, value)
        if power in (1, value - 1):
            continue
        for _ in range(twos - 1):
            power = power * power % value
            if power == value - 1:
                break
        else:
            return False
    return True


@dataclass(frozen=True)
class Instance:
    id: str
    field_kind: str
    bits: int
    modulus: int
    a: int
    b: int
    n: int
    h: int
    G: tuple[int, int]
    Q: tuple[int, int]

    def __post_init__(self):
        if any(type(point) is not tuple or len(point) != 2 for point in (self.G, self.Q)):
            raise ValueError("G and Q must be immutable coordinate pairs")
        if self.field_kind not in ("prime", "binary") or self.bits < 2 or self.n < 2 or self.h < 1:
            raise ValueError("invalid field or subgroup geometry")
        if self.modulus.bit_length() != self.bits + (self.field_kind == "binary"):
            raise ValueError("field modulus width mismatch")
        limit = self.modulus if self.field_kind == "prime" else 1 << self.bits
        if any(type(v) is not int or not 0 <= v < limit for v in (self.a, self.b, *self.G, *self.Q)):
            raise ValueError("noncanonical field parameter")

    @property
    def field_bytes(self):
        return (self.bits + 7) // 8

    @property
    def scalar_bytes(self):
        return (self.n.bit_length() + 7) // 8

    @property
    def equation(self):
        return "y^2=x^3+a*x+b" if self.field_kind == "prime" else "y^2+x*y=x^3+a*x^2+b"

    @cached_property
    def _base_record(self):
        g_hex = (hex(self.G[0]), hex(self.G[1]))
        q_hex = (hex(self.Q[0]), hex(self.Q[1]))
        base = {
            "id": self.id, "field_kind": self.field_kind, "bits": self.bits,
            "modulus": hex(self.modulus), "a": hex(self.a), "b": hex(self.b),
            "n": hex(self.n), "h": self.h,
            "G": None, "Q": None,
            "coordinate_encoding": "affine-xy-be", "equation": self.equation,
        }
        return base, g_hex, q_hex

    def _record(self):
        base, g_hex, q_hex = self._base_record
        return {**base, "G": list(g_hex), "Q": list(q_hex)}

    @cached_property
    def instance_sha256(self):
        return hashlib.sha256(json.dumps(self._record(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    def public(self):
        return {**self._record(), "instance_sha256": self.instance_sha256}

    @cached_property
    def _gf2_ops(self):
        m = self.bits
        mod = self.modulus
        r_poly = mod ^ (1 << m)
        if r_poly.bit_count() <= 8:
            mask = (1 << m) - 1
            shifts = tuple(i for i in range(m) if (r_poly >> i) & 1)

            def reduce_poly(c: int) -> int:
                while c >> m:
                    hi = c >> m
                    c &= mask
                    for s in shifts:
                        c ^= hi << s
                return c
        else:
            def reduce_poly(c: int) -> int:
                return polynomial_remainder(c, mod)

        def fmul(x: int, y: int) -> int:
            if not x or not y:
                return 0
            return reduce_poly(_clmul4(x, y))

        def fsqr(x: int) -> int:
            if not x:
                return 0
            return reduce_poly(_gf2_square_raw(x))

        return fmul, fsqr, reduce_poly

    @cached_property
    def _is_field(self) -> bool:
        if self.field_kind == "prime":
            return is_probable_prime(self.modulus)
        return polynomial_is_irreducible(self.modulus)

    @property
    def _rust_handle(self) -> int:
        if _rust_accel.get_lib() is None:
            return -1
        cached = self.__dict__.get("_cached_rust_handle")
        if cached is None:
            cached = _rust_accel.register_curve(
                self.field_kind, self.bits, self.modulus,
                self.a, self.b, self.n, self.G, self.Q,
            )
            object.__setattr__(self, "_cached_rust_handle", cached)
        return cached

    def on_curve(self, point: Point):
        if point is None:
            return True
        if not isinstance(point, (tuple, list)) or len(point) != 2:
            return False
        x, y = point
        limit = self.modulus if self.field_kind == "prime" else 1 << self.bits
        if type(x) is not int or type(y) is not int or not (0 <= x < limit and 0 <= y < limit):
            return False
        if self.field_kind == "prime":
            return (y * y - x * x * x - self.a * x - self.b) % self.modulus == 0
        fmul, fsqr, _ = self._gf2_ops
        xx = fsqr(x)
        ax2 = 0 if self.a == 0 else (xx if self.a == 1 else fmul(self.a, xx))
        return (fsqr(y) ^ fmul(x, y) ^ fmul(xx, x) ^ ax2 ^ self.b) == 0

    def _require_point(self, point):
        if not self.on_curve(point):
            raise ValueError("point is not canonical on this curve")

    def _fmul(self, a, b):
        if a < 0 or b < 0 or a >> self.bits or b >> self.bits:
            raise ValueError("noncanonical field element")
        return self._gf2_ops[0](a, b)

    def neg(self, point):
        self._require_point(point)
        if point is None:
            return None
        x, y = point
        return (x, (-y) % self.modulus) if self.field_kind == "prime" else (x, x ^ y)

    def add(self, left, right):
        self._require_point(left)
        self._require_point(right)
        return self._add(tuple(left) if left is not None else None,
                         tuple(right) if right is not None else None)

    def _add(self, left, right):
        if left is None:
            return right
        if right is None:
            return left
        x, y = left
        u, v = right
        if self.field_kind == "prime":
            p = self.modulus
            if x == u:
                if (y + v) % p == 0:
                    return None
                slope = (3 * x * x + self.a) * pow(2 * y, -1, p) % p
            else:
                slope = (v - y) * pow(u - x, -1, p) % p
            z = (slope * slope - x - u) % p
            return z, (slope * (x - z) - y) % p
        fmul, fsqr, _ = self._gf2_ops
        if x == u:
            if y != v or x == 0:
                return None
            slope = x ^ fmul(y, binary_inverse(x, self.modulus))
            z = fsqr(slope) ^ slope ^ self.a
            return z, fsqr(x) ^ fmul(slope ^ 1, z)
        slope = fmul(y ^ v, binary_inverse(x ^ u, self.modulus))
        z = fsqr(slope) ^ slope ^ x ^ u ^ self.a
        return z, fmul(slope, x ^ z) ^ z ^ y

    @cached_property
    def _proj_ops(self):
        if self.field_kind == "prime":
            p = self.modulus
            a_coeff = self.a
            is_field = self._is_field

            def proj_double(P):
                if P is None:
                    return None
                X1, Y1, Z1 = P
                if Y1 == 0:
                    return None
                YY = Y1 * Y1 % p
                YYYY = YY * YY % p
                S = 4 * X1 * YY % p
                if Z1 == 1:
                    M = (3 * X1 * X1 + a_coeff) % p
                    Z3 = 2 * Y1 % p
                else:
                    ZZ = Z1 * Z1 % p
                    M = (3 * X1 * X1 + a_coeff * (ZZ * ZZ % p)) % p
                    Z3 = 2 * Y1 * Z1 % p
                if not Z3:
                    pow(2 * Y1, -1, p)
                X3 = (M * M - 2 * S) % p
                Y3 = (M * (S - X3) - 8 * YYYY) % p
                return (X3, Y3, Z3)

            def proj_add_affine(P, Q):
                if Q is None:
                    return P
                if P is None:
                    return (Q[0], Q[1], 1)
                X1, Y1, Z1 = P
                x2, y2 = Q
                if Z1 == 1:
                    H = (x2 - X1) % p
                    R = (y2 - Y1) % p
                    if H == 0:
                        return proj_double(P) if R == 0 else None
                    HH = H * H % p
                    HHH = H * HH % p
                    V = X1 * HH % p
                    X3 = (R * R - HHH - 2 * V) % p
                    Y3 = (R * (V - X3) - Y1 * HHH) % p
                    return (X3, Y3, H)
                Z1Z1 = Z1 * Z1 % p
                U2 = x2 * Z1Z1 % p
                S2 = y2 * Z1 * Z1Z1 % p
                H = (U2 - X1) % p
                R = (S2 - Y1) % p
                if H == 0:
                    return proj_double(P) if R == 0 else None
                Z3 = Z1 * H % p
                if not Z3:
                    pow(H, -1, p)
                HH = H * H % p
                HHH = H * HH % p
                V = X1 * HH % p
                X3 = (R * R - HHH - 2 * V) % p
                Y3 = (R * (V - X3) - Y1 * HHH) % p
                return (X3, Y3, Z3)

            def proj_to_affine(P):
                if P is None:
                    return None
                X, Y, Z = P
                if Z == 1:
                    return (X, Y)
                zi = pow(Z, -1, p)
                zi2 = zi * zi % p
                return (X * zi2 % p, Y * zi2 * zi % p)

            def batch_to_affine(points):
                if not is_field:
                    return [proj_to_affine(P) for P in points]
                out = [None] * len(points)
                need = []
                prefs = []
                acc = 1
                for i, P in enumerate(points):
                    if P is None:
                        continue
                    if P[2] == 1:
                        out[i] = (P[0], P[1])
                    else:
                        acc = acc * P[2] % p
                        need.append(i)
                        prefs.append(acc)
                if not need:
                    return out
                inv_acc = pow(acc, -1, p)
                for k in range(len(need) - 1, -1, -1):
                    idx = need[k]
                    X, Y, Z = points[idx]
                    zi = inv_acc * prefs[k - 1] % p if k else inv_acc
                    inv_acc = inv_acc * Z % p
                    zi2 = zi * zi % p
                    out[idx] = (X * zi2 % p, Y * zi2 * zi % p)
                return out

            return proj_double, proj_add_affine, proj_to_affine, batch_to_affine

        fmul, fsqr, _ = self._gf2_ops
        a_coeff = self.a
        b_coeff = self.b
        mod = self.modulus
        is_field = self._is_field

        def ld_double(P):
            if P is None:
                return None
            X1, Y1, Z1 = P
            if X1 == 0:
                return None
            T = fsqr(X1)
            if Z1 == 1:
                Z3 = T
                C = b_coeff
            else:
                U = fsqr(Z1)
                Z3 = fmul(T, U)
                if not Z3:
                    binary_inverse(Z1, mod)
                C = fmul(b_coeff, fsqr(U))
            X3 = fsqr(T) ^ C
            aZ3 = 0 if a_coeff == 0 else (Z3 if a_coeff == 1 else fmul(a_coeff, Z3))
            Y3 = fmul(C, Z3) ^ fmul(X3, fsqr(Y1) ^ aZ3 ^ C)
            return (X3, Y3, Z3)

        def ld_add_affine(P, Q):
            if Q is None:
                return P
            if P is None:
                return (Q[0], Q[1], 1)
            X1, Y1, Z1 = P
            x2, y2 = Q
            if Z1 == 1:
                A = Y1 ^ y2
                B = X1 ^ x2
                if B == 0:
                    return ld_double(P) if A == 0 else None
                C = B
            else:
                A = Y1 ^ fmul(y2, fsqr(Z1))
                B = X1 ^ fmul(x2, Z1)
                if B == 0:
                    return ld_double((x2, y2, 1)) if A == 0 else None
                C = fmul(B, Z1)
                if not C:
                    binary_inverse(B, mod)
            Z3 = fsqr(C)
            if not Z3:
                binary_inverse(C, mod)
            AC = fmul(A, C)
            B2 = fsqr(B)
            aZ3 = 0 if a_coeff == 0 else (Z3 if a_coeff == 1 else fmul(a_coeff, Z3))
            X3 = fsqr(A) ^ AC ^ fmul(B2, C) ^ aZ3
            I = fmul(x2, Z3) ^ X3
            Y3 = fmul(AC ^ Z3, I) ^ fmul(x2 ^ y2, fsqr(Z3))
            return (X3, Y3, Z3)

        def ld_to_affine(P):
            if P is None:
                return None
            X, Y, Z = P
            if Z == 1:
                return (X, Y)
            zi = binary_inverse(Z, mod)
            return (fmul(X, zi), fmul(Y, fsqr(zi)))

        def batch_to_affine(points):
            if not is_field:
                return [ld_to_affine(P) for P in points]
            out = [None] * len(points)
            need = []
            prefs = []
            acc = 1
            for i, P in enumerate(points):
                if P is None:
                    continue
                if P[2] == 1:
                    out[i] = (P[0], P[1])
                else:
                    acc = fmul(acc, P[2])
                    need.append(i)
                    prefs.append(acc)
            if not need:
                return out
            inv_acc = binary_inverse(acc, mod)
            for k in range(len(need) - 1, -1, -1):
                idx = need[k]
                X, Y, Z = points[idx]
                zi = fmul(inv_acc, prefs[k - 1]) if k else inv_acc
                inv_acc = fmul(inv_acc, Z)
                out[idx] = (fmul(X, zi), fmul(Y, fsqr(zi)))
            return out

        return ld_double, ld_add_affine, ld_to_affine, batch_to_affine

    @cached_property
    def _mul2_comb(self):
        """Joint 3-bit radix Comb table: rows[k][i | (j << 3)] == (i*8^k)G + (j*8^k)Q."""
        dbl, madd, _, batch_aff = self._proj_ops
        steps = (self.n.bit_length() + 2) // 3
        pow2_proj = []
        gk = (self.G[0], self.G[1], 1)
        qk = (self.Q[0], self.Q[1], 1)
        for _ in range(steps):
            g2 = dbl(gk)
            g4 = dbl(g2)
            q2 = dbl(qk)
            q4 = dbl(q2)
            pow2_proj.extend((gk, g2, g4, qk, q2, q4))
            gk = dbl(g4)
            qk = dbl(q4)
        pow2_aff = batch_aff(pow2_proj)

        odd_proj = []
        for k in range(steps):
            g1, g2, g4, q1, q2, q4 = pow2_aff[6 * k:6 * (k + 1)]
            g2p = (g2[0], g2[1], 1) if g2 else None
            g4p = (g4[0], g4[1], 1) if g4 else None
            g6p = madd(g4p, g2)
            q2p = (q2[0], q2[1], 1) if q2 else None
            q4p = (q4[0], q4[1], 1) if q4 else None
            q6p = madd(q4p, q2)
            odd_proj.extend((
                madd(g2p, g1),
                madd(g4p, g1),
                g6p,
                madd(g6p, g1),
                madd(q2p, q1),
                madd(q4p, q1),
                q6p,
                madd(q6p, q1),
            ))
        odd_aff = batch_aff(odd_proj)

        cross_proj = []
        gs_rows = []
        qs_rows = []
        for k in range(steps):
            g1, g2, g4, q1, q2, q4 = pow2_aff[6 * k:6 * (k + 1)]
            g3, g5, g6, g7, q3, q5, q6, q7 = odd_aff[8 * k:8 * (k + 1)]
            gs = (None, g1, g2, g3, g4, g5, g6, g7)
            qs = (None, q1, q2, q3, q4, q5, q6, q7)
            gs_rows.append(gs)
            qs_rows.append(qs)
            for j in range(1, 8):
                qj = qs[j]
                qp = (qj[0], qj[1], 1) if qj else None
                for i in range(1, 8):
                    cross_proj.append(madd(qp, gs[i]))
        cross_aff = batch_aff(cross_proj)

        rows = []
        cursor = 0
        for k in range(steps):
            gs = gs_rows[k]
            qs = qs_rows[k]
            row = [None] * 64
            for i in range(1, 8):
                row[i] = gs[i]
            for j in range(1, 8):
                row[j << 3] = qs[j]
                base = j << 3
                for i in range(1, 8):
                    row[base | i] = cross_aff[cursor]
                    cursor += 1
            rows.append(tuple(row))
        return tuple(rows)

    def _mul2_proj(self, a: int, b: int):
        a %= self.n
        b %= self.n
        if not a and not b:
            return None
        rows = self._mul2_comb
        _, madd, _, _ = self._proj_ops
        acc = None
        k = 0
        while a or b:
            idx = (a & 7) | ((b & 7) << 3)
            if idx:
                pt = rows[k][idx]
                if pt is not None:
                    acc = madd(acc, pt)
            a >>= 3
            b >>= 3
            k += 1
        return acc

    def mul(self, scalar, point, reduce=False):
        if type(scalar) is not int:
            raise TypeError("scalar must be integer")
        self._require_point(point)
        point = tuple(point) if point is not None else None
        if reduce:
            scalar %= self.n
        if scalar < 0:
            scalar, point = -scalar, self.neg(point)
        if point is None or scalar == 0:
            return None
        rh = self._rust_handle
        if rh >= 0 and scalar.bit_length() <= 511:
            return _rust_accel.curve_mul(rh, scalar, point, self.field_bytes)
        if not self._is_field:
            result = None
            cur = point
            while scalar:
                if scalar & 1:
                    result = self._add(result, cur)
                scalar >>= 1
                if scalar:
                    cur = self._add(cur, cur)
            return result
        dbl, madd, to_aff, _ = self._proj_ops
        if point == self.G and scalar < self.n:
            return to_aff(self._mul2_proj(scalar, 0))
        if point == self.Q and scalar < self.n:
            return to_aff(self._mul2_proj(0, scalar))
        acc = (point[0], point[1], 1)
        for shift in range(scalar.bit_length() - 2, -1, -1):
            acc = dbl(acc)
            if (scalar >> shift) & 1:
                acc = madd(acc, point)
        return to_aff(acc)

    def mul2(self, a, b):
        if type(a) is not int or type(b) is not int:
            raise TypeError("coefficients must be integers")
        rh = self._rust_handle
        if rh >= 0:
            a, b = a % self.n, b % self.n
            return _rust_accel.curve_mul2(rh, a, b, self.field_bytes)
        if not self._is_field:
            a, b = a % self.n, b % self.n
            table = (None, self.G, self.Q, self._add(self.G, self.Q))
            result = None
            for shift in range(max(a.bit_length(), b.bit_length()) - 1, -1, -1):
                result = self._add(result, result)
                result = self._add(result, table[((a >> shift) & 1) | (((b >> shift) & 1) << 1)])
            return result
        return self._proj_ops[2](self._mul2_proj(a, b))

    def mul2_equals(self, a: int, b: int, target: Point) -> bool:
        """Check whether a*G + b*Q == target without a final field inversion."""
        if type(a) is not int or type(b) is not int:
            raise TypeError("coefficients must be integers")
        rh = self._rust_handle
        if rh >= 0 and target is not None:
            a, b = a % self.n, b % self.n
            return _rust_accel.curve_mul2_equals(rh, a, b, target)
        if not self._is_field:
            return self.mul2(a, b) == target
        proj = self._mul2_proj(a, b)
        if proj is None or target is None:
            return proj is None and target is None
        X, Y, Z = proj
        tx, ty = target
        if Z == 1:
            return X == tx and Y == ty
        if self.field_kind == "prime":
            p = self.modulus
            z2 = Z * Z % p
            return (tx * z2 - X) % p == 0 and (ty * (z2 * Z % p) - Y) % p == 0
        fmul, fsqr, _ = self._gf2_ops
        return fmul(tx, Z) == X and fmul(ty, fsqr(Z)) == Y

    def validate(self, *, check_orders=True):
        checks = {"G_on_curve": self.on_curve(self.G), "Q_on_curve": self.on_curve(self.Q),
                  "n_probable_prime": is_probable_prime(self.n)}
        if self.field_kind == "prime":
            checks.update(p_probable_prime=is_probable_prime(self.modulus),
                          nonsingular=(4 * self.a**3 + 27 * self.b**2) % self.modulus != 0)
            q = self.modulus
        else:
            checks.update(polynomial_irreducible=polynomial_is_irreducible(self.modulus), nonsingular=self.b != 0)
            q = 1 << self.bits
        checks["hn_in_hasse_interval"] = abs(self.h * self.n - (q + 1)) <= isqrt(4 * q)
        checks["n_exceeds_hasse_interval_width"] = self.n > 2 * isqrt(4 * q)
        if check_orders:
            checks.update(nG_identity=self.mul(self.n, self.G) is None, nQ_identity=self.mul(self.n, self.Q) is None)
        failed = [name for name, passed in checks.items() if not passed]
        if failed:
            raise ValueError(f"{self.id}: invalid instance parameters: {', '.join(failed)}")
        return checks
