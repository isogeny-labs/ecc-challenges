//! Generate fresh small-bit-size ECDLP challenge instances (std-only, zero deps).
//!
//! Rust port of `scripts/generate_small_challenges.py`: creates new challenge
//! curves in the three Certicom families (Koblitz binary, random binary,
//! random prime) at bit sizes below the published ECC-Challenges list and
//! prints records in the same JSON format as
//! `src/ecc_challenges/multicurve/instances.json`.
//!
//! Construction: pick a random field and curve, find random points, recover
//! the group order from BSGS point orders inside the Hasse interval (Koblitz
//! orders via the fast Lucas trace recursion), factor with Pollard rho, and
//! keep the largest prime factor `n` above `--min-n-bits`. The challenge point
//! is `Q = k*G` for a planted secret `k` written to a separate secrets file.
//!
//! Usage:
//!   cargo run --release --bin challenge_gen -- \
//!       --kind koblitz --bits 41 --count 1 --seed 1 \
//!       --out challenges.json --secrets secrets.json

use std::collections::HashMap;
use std::fmt::Write as _;
use std::io::Read;

use ecc_accel::{AffinePt, CurveCtx, FpCtx, Gf2mCtx, ProjPt, U512};

// ============================================================================
// U512 helpers
// ============================================================================

const MAX512: U512 = U512([u64::MAX; 8]);

fn u(v: u64) -> U512 {
    U512([v, 0, 0, 0, 0, 0, 0, 0])
}

fn power_of_two(bit: usize) -> U512 {
    let mut out = U512::ZERO;
    out.0[bit >> 6] = 1u64 << (bit & 63);
    out
}

fn is_even(a: &U512) -> bool {
    a.0[0] & 1 == 0
}

fn shr1(a: &U512) -> U512 {
    let mut out = *a;
    out.shr_small(1);
    out
}

fn shl(a: &U512, bits: usize) -> U512 {
    let mut out = U512::ZERO;
    let w = bits >> 6;
    let b = bits & 63;
    for i in 0..8 {
        if i + w < 8 {
            out.0[i + w] |= a.0[i] << b;
            if b != 0 && i + w + 1 < 8 {
                out.0[i + w + 1] |= a.0[i] >> (64 - b);
            }
        }
    }
    out
}

/// Long division: (quotient, remainder).
fn div_rem(a: &U512, b: &U512) -> (U512, U512) {
    assert!(!b.is_zero(), "division by zero");
    let mut q = U512::ZERO;
    let mut r = U512::ZERO;
    for i in (0..a.bit_len()).rev() {
        r = shl(&r, 1);
        if a.bit(i) {
            r.0[0] |= 1;
        }
        if r >= *b {
            r = r.sub_raw(b).0;
            q.0[i >> 6] |= 1u64 << (i & 63);
        }
    }
    (q, r)
}

/// Deterministic Miller-Rabin for n < 2^64 (known 12-base set).
fn is_probable_prime64(n: u64) -> bool {
    if n < 2 {
        return false;
    }
    for p in [2u64, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37] {
        if n % p == 0 {
            return n == p;
        }
    }
    let mut d = n - 1;
    let mut twos = 0u32;
    while d & 1 == 0 {
        d >>= 1;
        twos += 1;
    }
    'base: for a in [2u64, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37] {
        let mut x = pow_mod64(a % n, &u(d), n);
        if x == 1 || x == n - 1 {
            continue;
        }
        for _ in 1..twos {
            x = mul_mod64(x, x, n);
            if x == n - 1 {
                continue 'base;
            }
        }
        return false;
    }
    true
}

fn div_rem_small(a: &U512, d: u64) -> (U512, u64) {
    let mut rem = 0u128;
    let mut out = [0u64; 8];
    for i in (0..8).rev() {
        let cur = (rem << 64) | a.0[i] as u128;
        out[i] = (cur / d as u128) as u64;
        rem = cur % d as u128;
    }
    (U512(out), rem as u64)
}

fn mul_small(a: &U512, s: u64) -> U512 {
    let mut out = U512::ZERO;
    let mut carry = 0u128;
    for i in 0..8 {
        let v = a.0[i] as u128 * s as u128 + carry;
        out.0[i] = v as u64;
        carry = v >> 64;
    }
    out
}

// ============================================================================
// Generic Montgomery context for any odd modulus (no primality requirement)
// ============================================================================

struct MontCtx {
    n: U512,
    limbs: usize,
    n0_inv: u64,
    r_one: U512, // R mod n
    r2: U512,    // R^2 mod n
}

impl MontCtx {
    fn new(n: U512) -> Option<Self> {
        let bits = n.bit_len();
        if !(3..=511).contains(&bits) || is_even(&n) {
            return None;
        }
        let limbs = bits.div_ceil(64);
        let mut inv = 1u64;
        for _ in 0..6 {
            inv = inv.wrapping_mul(2u64.wrapping_sub(n.0[0].wrapping_mul(inv)));
        }
        let n0_inv = inv.wrapping_neg();
        let mut r_one = U512::ONE;
        for _ in 0..(64 * limbs) {
            r_one = r_one.add_mod(&r_one, &n);
        }
        let mut r2 = r_one;
        for _ in 0..(64 * limbs) {
            r2 = r2.add_mod(&r2, &n);
        }
        Some(Self { n, limbs, n0_inv, r_one, r2 })
    }
    #[inline]
    fn to_mont(&self, x: &U512) -> U512 {
        self.mul(x, &self.r2)
    }
    #[inline]
    fn from_mont(&self, x: &U512) -> U512 {
        self.mul(x, &U512::ONE)
    }
    /// CIOS Montgomery multiplication (same shape as FpCtx::mul).
    #[inline]
    fn mul(&self, a: &U512, b: &U512) -> U512 {
        let l = self.limbs;
        let mut t = [0u64; 10];
        for i in 0..l {
            let ai = a.0[i] as u128;
            let mut carry = 0u128;
            for j in 0..l {
                let prod = ai * (b.0[j] as u128) + (t[j] as u128) + carry;
                t[j] = prod as u64;
                carry = prod >> 64;
            }
            let sum = (t[l] as u128) + carry;
            t[l] = sum as u64;
            t[l + 1] = (sum >> 64) as u64;
            let m = t[0].wrapping_mul(self.n0_inv) as u128;
            let mut carry2 = ((t[0] as u128) + m * (self.n.0[0] as u128)) >> 64;
            for j in 1..l {
                let prod = m * (self.n.0[j] as u128) + (t[j] as u128) + carry2;
                t[j - 1] = prod as u64;
                carry2 = prod >> 64;
            }
            let sum2 = (t[l] as u128) + carry2;
            t[l - 1] = sum2 as u64;
            t[l] = ((sum2 >> 64) as u64) + t[l + 1];
            t[l + 1] = 0;
        }
        let mut out = U512::ZERO;
        out.0[..l].copy_from_slice(&t[..l]);
        if t[l] != 0 || out >= self.n {
            out.sub_raw(&self.n).0
        } else {
            out
        }
    }
    #[inline]
    fn sqr(&self, a: &U512) -> U512 {
        self.mul(a, a)
    }
    fn pow(&self, base_mont: &U512, exp: &U512) -> U512 {
        let bits = exp.bit_len();
        if bits == 0 {
            return self.r_one;
        }
        let mut acc = *base_mont;
        for bit in (0..bits - 1).rev() {
            acc = self.sqr(&acc);
            if exp.bit(bit) {
                acc = self.mul(&acc, base_mont);
            }
        }
        acc
    }
    /// Modular power in canonical form: base^exp mod n.
    fn pow_canonical(&self, base: &U512, exp: &U512) -> U512 {
        self.from_mont(&self.pow(&self.to_mont(base), exp))
    }
}

/// Modular multiplication; Montgomery CIOS above 64 bits.
fn mul_mod(a: &U512, b: &U512, m: &U512) -> U512 {
    if m.bit_len() <= 64 {
        return u(mul_mod64(a.0[0], b.0[0], m.0[0]));
    }
    let ctx = MontCtx::new(*m).expect("odd modulus in range");
    ctx.from_mont(&ctx.mul(&ctx.to_mont(a), &ctx.to_mont(b)))
}

#[inline]
fn mul_mod64(a: u64, b: u64, m: u64) -> u64 {
    ((a as u128 * b as u128) % m as u128) as u64
}

fn pow_mod(base: U512, exp: &U512, m: &U512) -> U512 {
    if m.bit_len() <= 64 {
        return u(pow_mod64(base.0[0] % m.0[0], exp, m.0[0]));
    }
    MontCtx::new(*m).expect("odd modulus in range").pow_canonical(&base, exp)
}

fn pow_mod64(base: u64, exp: &U512, m: u64) -> u64 {
    let mut acc = 1u64;
    for i in (0..exp.bit_len()).rev() {
        acc = mul_mod64(acc, acc, m);
        if exp.bit(i) {
            acc = mul_mod64(acc, base, m);
        }
    }
    acc
}

fn isqrt(n: &U512) -> U512 {
    if n.is_zero() {
        return U512::ZERO;
    }
    let mut x = power_of_two(n.bit_len().div_ceil(2));
    loop {
        let (q, _) = div_rem(n, &x);
        let y = shr1(&x.add_mod(&q, &MAX512));
        if y >= x {
            return x;
        }
        x = y;
    }
}

fn to_hex(a: &U512) -> String {
    let mut bytes = [0u8; 64];
    a.to_be_bytes(64, &mut bytes);
    let first = bytes.iter().position(|&b| b != 0).unwrap_or(63);
    let mut s = String::from("0x");
    for (i, b) in bytes[first..].iter().enumerate() {
        if i == 0 {
            write!(s, "{:x}", b).unwrap();
        } else {
            write!(s, "{:02x}", b).unwrap();
        }
    }
    s
}

// ============================================================================
// RNG: /dev/urandom-seeded splitmix64 stream (std-only)
// ============================================================================

struct Rng(u64);

impl Rng {
    fn new(seed: u64) -> Self {
        let mut key = seed ^ 0x9e3779b97f4a7c15;
        if let Ok(mut f) = std::fs::File::open("/dev/urandom") {
            let mut buf = [0u8; 8];
            if f.read_exact(&mut buf).is_ok() {
                key ^= u64::from_le_bytes(buf);
            }
        }
        Self(key)
    }
    /// Deterministic stream (for challenge ids only).
    fn deterministic(seed: u64) -> Self {
        Self(seed.wrapping_mul(0x9e3779b97f4a7c15).wrapping_add(0x632be59bd9b4e019))
    }
    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9e3779b97f4a7c15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
        z ^ (z >> 31)
    }
    /// Uniform in [0, limit) via rejection.
    fn below(&mut self, limit: &U512) -> U512 {
        let bits = limit.bit_len();
        loop {
            let mut out = U512::ZERO;
            for limb in out.0.iter_mut() {
                *limb = self.next();
            }
            for i in 0..8 {
                if i * 64 >= bits {
                    out.0[i] = 0;
                } else if (i + 1) * 64 > bits {
                    out.0[i] &= (1u64 << (bits - i * 64)) - 1;
                }
            }
            if out < *limit {
                return out;
            }
        }
    }
    /// Random odd value with exactly `bits` bits (candidate prime).
    fn odd_with_bits(&mut self, bits: usize) -> U512 {
        let mut out = self.below(&power_of_two(bits));
        out = out.xor(&power_of_two(bits - 1));
        out.0[0] |= 1;
        out
    }
}

// ============================================================================
// primality (Miller-Rabin; deterministic bases below 2^64, 24 random beyond)
// ============================================================================

fn is_probable_prime(n: &U512, rng: &mut Rng) -> bool {
    if *n < u(2) {
        return false;
    }
    for p in [2u64, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37] {
        let (_, r) = div_rem_small(n, p);
        if r == 0 {
            return *n == u(p);
        }
    }
    if n.bit_len() <= 64 {
        return is_probable_prime64(n.0[0]);
    }
    let mut d = n.sub_raw(&U512::ONE).0;
    let mut twos = 0usize;
    while is_even(&d) {
        d = shr1(&d);
        twos += 1;
    }
    let nm1 = n.sub_raw(&U512::ONE).0;
    let bases: Vec<U512> = if n.bit_len() <= 64 {
        [2u64, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37].iter().map(|&b| u(b)).collect()
    } else {
        (0..24).map(|_| rng.below(&n.sub_raw(&u(3)).0).add_mod(&u(2), n)).collect()
    };
    'base: for base in bases {
        if base.is_zero() {
            continue;
        }
        let mut x = pow_mod(base, &d, n);
        if x == U512::ONE || x == nm1 {
            continue;
        }
        for _ in 1..twos {
            x = mul_mod(&x, &x, n);
            if x == nm1 {
                continue 'base;
            }
        }
        return false;
    }
    true
}

// ============================================================================
// GF(2) polynomial helpers (Rabin irreducibility test)
// ============================================================================

fn poly_deg(a: &U512) -> i64 {
    a.bit_len() as i64 - 1
}

fn poly_rem(mut a: U512, m: &U512) -> U512 {
    let dm = poly_deg(m);
    loop {
        let da = poly_deg(&a);
        if da < dm {
            return a;
        }
        a = a.xor(&shl(m, (da - dm) as usize));
    }
}

fn poly_gcd(mut a: U512, mut b: U512) -> U512 {
    while !b.is_zero() {
        let r = poly_rem(a, &b);
        a = b;
        b = r;
    }
    a
}

fn poly_is_irreducible(f: &U512, m: usize, gf: &Gf2mCtx) -> bool {
    if m == 1 {
        return true;
    }
    let mut mm = m as u64;
    let mut divs = Vec::new();
    let mut d = 2u64;
    while d * d <= mm {
        if mm % d == 0 {
            divs.push(d);
            while mm % d == 0 {
                mm /= d;
            }
        }
        d += 1;
    }
    if mm > 1 {
        divs.push(mm);
    }
    let x = u(2);
    let mut xp = x;
    for i in 1..=m {
        xp = gf.sqr(&xp);
        if divs.iter().any(|&dv| i == m / dv as usize) && poly_gcd(xp.xor(&x), *f) != U512::ONE {
            return false;
        }
    }
    xp == x
}

fn random_irreducible(bits: usize, rng: &mut Rng) -> U512 {
    loop {
        let mut f = rng.below(&power_of_two(bits));
        f = f.xor(&power_of_two(bits)); // degree exactly `bits`
        f.0[0] |= 1;
        if let Some(gf) = Gf2mCtx::new(bits, f) {
            if poly_is_irreducible(&f, bits, &gf) {
                return f;
            }
        }
    }
}

// ============================================================================
// factoring (Pollard rho with shift-and-add mulmod; fine at small sizes)
// ============================================================================

fn gcd(a: &U512, b: &U512) -> U512 {
    let (mut a, mut b) = (*a, *b);
    while !b.is_zero() {
        let r = a.rem_general(&b);
        a = b;
        b = r;
    }
    a
}

fn pollard_rho(n: &U512, rng: &mut Rng) -> U512 {
    if is_even(n) {
        return u(2);
    }
    if n.bit_len() <= 64 {
        return u(pollard_rho64(n.0[0], rng));
    }
    // Work in the Montgomery domain: gcd((x-y)*R, n) == gcd(x-y, n).
    let ctx = MontCtx::new(*n).expect("odd modulus in range");
    loop {
        let mut x = ctx.to_mont(&rng.below(&n.sub_raw(&u(3)).0).add_mod(&u(2), n));
        let mut y = x;
        let c = ctx.to_mont(&rng.below(&n.sub_raw(&U512::ONE).0).add_mod(&U512::ONE, n));
        let mut d = U512::ONE;
        for _ in 0..(1u32 << 20) {
            x = ctx.sqr(&x).add_mod(&c, n);
            y = ctx.sqr(&y).add_mod(&c, n);
            y = ctx.sqr(&y).add_mod(&c, n);
            let diff = if x >= y { x.sub_raw(&y).0 } else { y.sub_raw(&x).0 };
            d = gcd(&diff, n);
            if d != U512::ONE {
                break;
            }
        }
        if d != U512::ONE && d != *n {
            return d;
        }
    }
}

fn pollard_rho64(n: u64, rng: &mut Rng) -> u64 {
    if n & 1 == 0 {
        return 2;
    }
    let gcd64 = |a: u64, b: u64| -> u64 {
        let (mut a, mut b) = (a, b);
        while b != 0 {
            let r = a % b;
            a = b;
            b = r;
        }
        a
    };
    loop {
        let mut x = 2 + rng.next() % (n - 3);
        let mut y = x;
        let c = 1 + rng.next() % (n - 1);
        let mut d = 1u64;
        for _ in 0..(1u32 << 20) {
            x = (mul_mod64(x, x, n) + c) % n;
            y = (mul_mod64(y, y, n) + c) % n;
            y = (mul_mod64(y, y, n) + c) % n;
            d = gcd64(x.abs_diff(y), n);
            if d != 1 {
                break;
            }
        }
        if d != 1 && d != n {
            return d;
        }
    }
}

/// Full factorization (probable-prime leaves), unsorted, with multiplicity.
fn factor(n: &U512, rng: &mut Rng) -> Vec<U512> {
    let mut out = Vec::new();
    let mut stack = vec![*n];
    while let Some(m) = stack.pop() {
        if m == U512::ONE {
            continue;
        }
        if is_probable_prime(&m, rng) {
            out.push(m);
        } else {
            let d = pollard_rho(&m, rng);
            let (q, _) = div_rem(&m, &d);
            stack.push(d);
            stack.push(q);
        }
    }
    out
}

// ============================================================================
// Koblitz group order via the Lucas trace recursion, arbitrary degree
// ============================================================================

/// Signed integer as (magnitude, is_negative).
type Signed = (U512, bool);

fn signed_add(x: Signed, y: Signed) -> Signed {
    let (xm, xn) = x;
    let (ym, yn) = y;
    if xn == yn {
        let (sum, carry) = xm.add_raw(&ym);
        assert!(carry == 0, "signed add overflow");
        (sum, xn)
    } else if xm >= ym {
        (xm.sub_raw(&ym).0, xn)
    } else {
        (ym.sub_raw(&xm).0, yn)
    }
}

fn signed_neg(x: Signed) -> Signed {
    (x.0, !x.1 && !x.0.is_zero())
}

fn koblitz_group_order(a: u64, m: usize) -> Option<U512> {
    if m > 511 {
        return None;
    }
    let mu_neg = a == 0; // t1 = 1 if a == 1 else -1
    let mut t0: Signed = (u(2), false);
    let mut t: Signed = (U512::ONE, mu_neg);
    for _ in 0..(m - 1) {
        // next = mu*t - 2*t0
        let mut term1 = t;
        if mu_neg {
            term1 = signed_neg(term1);
        }
        let term2: Signed = (shl(&t0.0, 1), !t0.1);
        let next = signed_add(term1, term2);
        t0 = t;
        t = next;
    }
    // order = 2^m + 1 - t
    let base: Signed = (power_of_two(m).add_mod(&U512::ONE, &MAX512), false);
    let (mag, neg) = signed_add(base, signed_neg(t));
    if neg || mag.is_zero() {
        return None;
    }
    Some(mag)
}

// ============================================================================
// point finding
// ============================================================================

fn tonelli(r: &U512, p: &U512) -> Option<U512> {
    if r.is_zero() {
        return Some(U512::ZERO);
    }
    if div_rem_small(p, 4).1 == 3 {
        let e = div_rem(&p.add_mod(&U512::ONE, p), &u(4)).0;
        return Some(pow_mod(*r, &e, p));
    }
    let mut q = p.sub_raw(&U512::ONE).0;
    let mut s = 0usize;
    while is_even(&q) {
        q = shr1(&q);
        s += 1;
    }
    let pm1h = shr1(&p.sub_raw(&U512::ONE).0);
    let mut z = u(2);
    while pow_mod(z, &pm1h, p) != p.sub_raw(&U512::ONE).0 {
        z = z.add_mod(&U512::ONE, p);
    }
    let mut m = s;
    let mut c = pow_mod(z, &q, p);
    let mut t = pow_mod(*r, &q, p);
    let mut rr = pow_mod(*r, &div_rem(&q.add_mod(&U512::ONE, p), &u(2)).0, p);
    while t != U512::ONE {
        let mut i = 1usize;
        let mut tmp = mul_mod(&t, &t, p);
        while tmp != U512::ONE {
            tmp = mul_mod(&tmp, &tmp, p);
            i += 1;
            if i >= m {
                return None;
            }
        }
        let b = pow_mod(c, &power_of_two(m - i - 1), p);
        m = i;
        c = mul_mod(&b, &b, p);
        t = mul_mod(&t, &c, p);
        rr = mul_mod(&rr, &b, p);
    }
    Some(rr)
}

fn random_point_prime(p: &U512, a: &U512, b: &U512, rng: &mut Rng) -> Option<AffinePt> {
    FpCtx::new(*p)?; // sanity: p is prime and in range
    let pm1h = shr1(&p.sub_raw(&U512::ONE).0);
    for _ in 0..4096 {
        let x = rng.below(p);
        let rhs = mul_mod(&mul_mod(&x, &x, p), &x, p)
            .add_mod(&mul_mod(a, &x, p), p)
            .add_mod(b, p);
        if pow_mod(rhs, &pm1h, p) != U512::ONE {
            continue;
        }
        let mut y = tonelli(&rhs, p)?;
        if rng.next() & 1 == 1 {
            y = y.neg_mod(p);
        }
        return Some(AffinePt { x, y });
    }
    None
}

fn half_trace(beta: &U512, m: usize, gf: &Gf2mCtx) -> U512 {
    let mut t = *beta;
    let mut b = *beta;
    for _ in 0..(m - 1) / 2 {
        b = gf.sqr(&gf.sqr(&b));
        t = t.xor(&b);
    }
    t
}

fn random_point_binary(bits: usize, a: &U512, b: &U512, gf: &Gf2mCtx, rng: &mut Rng) -> Option<AffinePt> {
    let lim = power_of_two(bits);
    for _ in 0..4096 {
        let x = rng.below(&lim);
        if x.is_zero() {
            continue;
        }
        let xx = gf.mul(&x, &x);
        let c = gf.mul(&xx, &x).xor(&gf.mul(a, &xx)).xor(b);
        let xinv = gf.inv(&x)?;
        let beta = gf.mul(&c, &gf.mul(&xinv, &xinv));
        let t = half_trace(&beta, bits, gf);
        if gf.sqr(&t).xor(&t) != beta {
            continue;
        }
        let mut y = gf.mul(&t, &x);
        if rng.next() & 1 == 1 {
            y = y.xor(&x);
        }
        return Some(AffinePt { x, y });
    }
    None
}

// ============================================================================
// point order via BSGS over the Hasse interval
// ============================================================================

fn probe_ctx(is_binary: bool, bits: usize, modulus: U512, a: U512, b: U512, p: &AffinePt) -> Option<CurveCtx> {
    CurveCtx::new(is_binary, bits, modulus, a, b, u(2), *p, *p)
}

fn point_order(ctx: &CurveCtx, point: &AffinePt, q: &U512, rng: &mut Rng) -> Option<U512> {
    let s = isqrt(q).add_mod(&U512::ONE, &MAX512); // isqrt(q) + 1
    let two_s = s.add_mod(&s, &MAX512);
    let qp1 = q.add_mod(&U512::ONE, &MAX512);
    let lo = if qp1 >= two_s { qp1.sub_raw(&two_s).0 } else { U512::ZERO };
    let hi = qp1.add_mod(&two_s, &MAX512);
    let width = hi.sub_raw(&lo).0;
    let m = isqrt(&width).add_mod(&U512::ONE, &MAX512);
    let m64 = m.low_window(0, 64);
    // BSGS memory is O(m): refuse sizes that would need an absurd table.
    if m64 > (1u64 << 26) {
        eprintln!(
            "instance too large for BSGS order finding (table of ~2^{:.1} points); \
             challenge generation is practical up to ~100-bit fields",
            (m64 as f64).log2()
        );
        std::process::exit(1);
    }

    // Baby steps j*P as one projective chain, batch-converted with a single
    // field inversion (Montgomery trick) instead of one inversion per step.
    let p_int = ctx.to_internal_pt(point);
    let one_z = ctx.one_z();
    let mut baby_proj: Vec<Option<ProjPt>> = Vec::with_capacity((m64 + 1) as usize);
    baby_proj.push(None); // j = 0 is the identity
    let mut acc = Some(ProjPt { x: p_int.x, y: p_int.y, z: one_z });
    for _ in 1..=m64 {
        baby_proj.push(acc);
        acc = ctx.proj_add_affine(acc, p_int);
    }
    let t_baby = std::time::Instant::now();
    let baby_aff = ctx.batch_to_internal_affine(&baby_proj);
    if std::env::var("CG_TIME").is_ok() { eprintln!("baby chain+convert: {:?} (m={})", t_baby.elapsed(), m64); }
    let mut baby: HashMap<(U512, U512), u64> = HashMap::with_capacity((m64 + 1) as usize);
    baby.insert((U512::ZERO, U512::ZERO), 0);
    for (j, pt) in baby_aff.iter().enumerate().skip(1) {
        if let Some(pt) = pt {
            baby.entry((pt.x, pt.y)).or_insert(j as u64);
        }
    }

    // Giant steps (lo + i*m)*P, likewise one projective chain.
    let giant = ctx.mul_raw(m, Some(*point));
    let cur0 = ctx.mul_raw(lo, Some(*point));
    let mut giant_proj: Vec<Option<ProjPt>> = Vec::with_capacity((m64 + 2) as usize);
    let mut cur: Option<ProjPt> = cur0
        .map(|p| ctx.to_internal_pt(&p))
        .map(|p| ProjPt { x: p.x, y: p.y, z: one_z });
    let giant_int = giant.map(|p| ctx.to_internal_pt(&p));
    for _ in 0..=(m64 + 1) {
        giant_proj.push(cur);
        cur = match (cur, giant_int) {
            (Some(c), Some(g)) => ctx.proj_add_affine(Some(c), g),
            (None, Some(g)) => Some(ProjPt { x: g.x, y: g.y, z: one_z }),
            (c, None) => c,
        };
    }
    let t_giant = std::time::Instant::now();
    let giant_aff = ctx.batch_to_internal_affine(&giant_proj);
    if std::env::var("CG_TIME").is_ok() { eprintln!("giant chain+convert: {:?}", t_giant.elapsed()); }

    for (i, pt) in giant_aff.iter().enumerate() {
        let key = match pt {
            None => (U512::ZERO, U512::ZERO),
            Some(pt) => (pt.x, pt.y),
        };
        if let Some(&j) = baby.get(&key) {
            let im = mul_small(&m, i as u64);
            let ksum = lo.add_mod(&im, &MAX512);
            if ksum >= u(j) {
                let mut k = ksum.sub_raw(&u(j)).0;
                if !k.is_zero() && ctx.mul_raw(k, Some(*point)).is_none() {
                    // reduce to the exact order
                    for pfac in factor(&k, rng) {
                        loop {
                            let (kk, r) = div_rem(&k, &pfac);
                            if !r.is_zero() || ctx.mul_raw(kk, Some(*point)).is_some() {
                                break;
                            }
                            k = kk;
                        }
                    }
                    return Some(k);
                }
            }
        }
    }
    None
}

// ============================================================================
// instance generation
// ============================================================================

struct Instance {
    id: String,
    field_kind: &'static str,
    bits: usize,
    modulus: U512,
    a: U512,
    b: U512,
    n: U512,
    h: U512,
    g: AffinePt,
    q: AffinePt,
}

#[allow(clippy::too_many_arguments)]
fn finish(
    kind: &str,
    bits: usize,
    modulus: U512,
    a: U512,
    b: U512,
    _q: U512,
    n: U512,
    order_e: U512,
    seed: u64,
    rng: &mut Rng,
) -> (Instance, U512) {
    let is_binary = kind != "prime";
    let (h, _) = div_rem(&order_e, &n);
    // E is known and n is prime with n^2 > E, so n never divides h; thus
    // G = h*P has order n whenever n divides ord(P), checked with a single
    // scalar multiplication instead of a full BSGS per candidate.
    let g = loop {
        let pt = if is_binary {
            let gf = Gf2mCtx::new(bits, modulus).unwrap();
            random_point_binary(bits, &a, &b, &gf, rng)
        } else {
            random_point_prime(&modulus, &a, &b, rng)
        };
        let Some(pt) = pt else { continue };
        let Some(ctx) = probe_ctx(is_binary, bits, modulus, a, b, &pt) else { continue };
        let Some(g) = ctx.mul_raw(h, Some(pt)) else { continue };
        if ctx.mul_raw(n, Some(g)).is_none() {
            break g;
        }
    };
    let ctx = probe_ctx(is_binary, bits, modulus, a, b, &g).unwrap();
    // planted secret
    let k = loop {
        let k = rng.below(&n);
        if k >= u(2) {
            break k;
        }
    };
    let q_pt = ctx.mul_raw(k, Some(g)).expect("k*G must be affine");
    if ctx.mul_raw(n, Some(q_pt)).is_some() {
        panic!("internal error: n*Q != identity");
    }
    let mut det = Rng::deterministic(seed ^ (bits as u64) ^ match kind {
        "prime" => 0x11,
        "binary" => 0x22,
        _ => 0x33,
    });
    let id = format!("gen-{}{}-{:06x}", &kind[..2], bits, det.next() & 0xffffff);
    (
        Instance {
            id,
            field_kind: if is_binary { "binary" } else { "prime" },
            bits,
            modulus,
            a,
            b,
            n,
            h,
            g,
            q: q_pt,
        },
        k,
    )
}

fn generate(kind: &str, bits: usize, seed: u64, min_n_bits: usize, rng: &mut Rng) -> (Instance, U512) {
    if kind != "prime" && bits % 2 == 0 {
        panic!("binary/Koblitz generation requires odd degree (half-trace)");
    }
    let min_n = power_of_two(min_n_bits - 1);
    loop {
        let (modulus, mut a, b) = match kind {
            "prime" => loop {
                let p = rng.odd_with_bits(bits);
                if is_probable_prime(&p, rng) {
                    let a = rng.below(&p);
                    let b = rng.below(&p);
                    let disc = mul_small(&pow_mod(a, &u(3), &p), 4)
                        .add_mod(&mul_small(&mul_mod(&b, &b, &p), 27), &p);
                    if !disc.is_zero() {
                        break (p, a, b);
                    }
                }
            },
            "koblitz" => (random_irreducible(bits, rng), U512::ZERO, U512::ONE),
            _ => {
                let f = random_irreducible(bits, rng);
                let lim = power_of_two(bits);
                let mut b = rng.below(&lim);
                if b.is_zero() {
                    b = U512::ONE;
                }
                (f, rng.below(&lim), b)
            }
        };
        let q = if kind == "prime" { modulus } else { power_of_two(bits) };
        let is_binary = kind != "prime";

        if kind == "koblitz" {
            // #E depends only on (a, m), not on the irreducible polynomial:
            // retrying a new modulus can never help, so fail fast.
            let mut usable: Option<(U512, U512, u64)> = None;
            let mut report = String::new();
            for aa in [0u64, 1] {
                let e = koblitz_group_order(aa, bits).expect("degree above 511");
                let facs = factor(&e, rng);
                let n = facs.iter().max().copied().unwrap();
                let _ = write!(report, "a={} #E={} max_prime_factor={}; ", aa, to_hex(&e), to_hex(&n));
                if n >= min_n && is_probable_prime(&n, rng) && div_rem(&e, &n).1.is_zero() {
                    usable = Some((e, n, aa));
                    break;
                }
            }
            let Some((e, n, aa)) = usable else {
                eprintln!("koblitz-{}: no usable curve: {}", bits, report);
                eprintln!("pick a degree with a near-prime Koblitz group order, or lower --min-n-bits");
                std::process::exit(1);
            };
            a = u(aa);
            return finish(kind, bits, modulus, a, b, q, n, e, seed, rng);
        }

        // recover #E from the lcm of a few point orders
        let s = isqrt(&q).add_mod(&U512::ONE, &MAX512);
        let two_s = s.add_mod(&s, &MAX512);
        let qp1 = q.add_mod(&U512::ONE, &MAX512);
        let lo = if qp1 >= two_s { qp1.sub_raw(&two_s).0 } else { U512::ZERO };
        let hi = qp1.add_mod(&two_s, &MAX512);
        let mut lcm = U512::ONE;
        let mut found = U512::ZERO;
        let mut probes: Vec<(U512, AffinePt)> = Vec::new();
        for _ in 0..4 {
            let pt = if is_binary {
                let gf = Gf2mCtx::new(bits, modulus).unwrap();
                random_point_binary(bits, &a, &b, &gf, rng)
            } else {
                random_point_prime(&modulus, &a, &b, rng)
            };
            let Some(pt) = pt else { break };
            let Some(ctx) = probe_ctx(is_binary, bits, modulus, a, b, &pt) else { break };
            let Some(mord) = point_order(&ctx, &pt, &q, rng) else { break };
            // lcm = lcm * mord / gcd
            let g = gcd(&lcm, &mord);
            let (q1, _) = div_rem(&lcm, &g);
            lcm = mul_u512(&q1, &mord);
            probes.push((mord, pt));
            // unique multiple of lcm in [lo, hi]?
            let (mut t, r) = div_rem(&lo, &lcm);
            if !r.is_zero() {
                t = t.add_mod(&U512::ONE, &MAX512);
            }
            let v = mul_u512(&lcm, &t);
            if v >= lo && v <= hi {
                let v2 = mul_u512(&lcm, &t.add_mod(&U512::ONE, &MAX512));
                if v2 > hi {
                    found = v;
                    break;
                }
            }
        }
        if found.is_zero() {
            continue;
        }
        let facs = factor(&found, rng);
        let n = facs.iter().max().copied().unwrap();
        if n < min_n || !is_probable_prime(&n, rng) || !div_rem(&found, &n).1.is_zero() {
            continue; // smooth group: new field, don't burn attempts here
        }
        let _ = probes;
        return finish(kind, bits, modulus, a, b, q, n, found, seed, rng);
    }
}

/// 512-bit multiply (schoolbook, wraps mod 2^512; operands here are < 2^256).
fn mul_u512(a: &U512, b: &U512) -> U512 {
    let mut out = [0u64; 8];
    for i in 0..8 {
        let mut carry = 0u128;
        for j in 0..(8 - i) {
            let v = out[i + j] as u128 + a.0[i] as u128 * b.0[j] as u128 + carry;
            out[i + j] = v as u64;
            carry = v >> 64;
        }
    }
    U512(out)
}

// ============================================================================
// JSON output (instances.json record format)
// ============================================================================

fn instance_json(inst: &Instance) -> String {
    let equation = if inst.field_kind == "prime" {
        "y^2=x^3+a*x+b"
    } else {
        "y^2+x*y=x^3+a*x^2+b"
    };
    format!(
        concat!(
            "{{\n",
            "    \"G\": [\n      \"{}\",\n      \"{}\"\n    ],\n",
            "    \"Q\": [\n      \"{}\",\n      \"{}\"\n    ],\n",
            "    \"a\": \"{}\",\n    \"b\": \"{}\",\n",
            "    \"bits\": {},\n",
            "    \"coordinate_encoding\": \"affine-xy-be\",\n",
            "    \"equation\": \"{}\",\n",
            "    \"field_kind\": \"{}\",\n",
            "    \"h\": {},\n",
            "    \"id\": \"{}\",\n",
            "    \"modulus\": \"{}\",\n",
            "    \"n\": \"{}\"\n  }}"
        ),
        to_hex(&inst.g.x),
        to_hex(&inst.g.y),
        to_hex(&inst.q.x),
        to_hex(&inst.q.y),
        to_hex(&inst.a),
        to_hex(&inst.b),
        inst.bits,
        equation,
        inst.field_kind,
        inst.h.low_window(0, 64),
        inst.id,
        to_hex(&inst.modulus),
        to_hex(&inst.n),
    )
}

fn main() {
    let mut kind = String::new();
    let mut bits_list: Vec<usize> = Vec::new();
    let mut count = 1usize;
    let mut seed = 0u64;
    let mut min_n_bits: Option<usize> = None;
    let mut out: Option<String> = None;
    let mut secrets: Option<String> = None;
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        match arg.as_str() {
            "--kind" => kind = args.next().expect("--kind value"),
            "--bits" => {
                bits_list = args
                    .next()
                    .expect("--bits value")
                    .split(',')
                    .map(|s| s.parse().expect("bits"))
                    .collect()
            }
            "--count" => count = args.next().expect("--count value").parse().expect("count"),
            "--seed" => seed = args.next().expect("--seed value").parse().expect("seed"),
            "--min-n-bits" => {
                min_n_bits = Some(args.next().expect("--min-n-bits value").parse().expect("min-n-bits"))
            }
            "--out" => out = Some(args.next().expect("--out value")),
            "--secrets" => secrets = Some(args.next().expect("--secrets value")),
            _ => {
                eprintln!("unknown argument: {arg}");
                std::process::exit(2);
            }
        }
    }
    let kinds: Vec<&str> = match kind.as_str() {
        "all" => vec!["koblitz", "binary", "prime"],
        "koblitz" | "binary" | "prime" => vec![Box::leak(kind.into_boxed_str()) as &str],
        _ => {
            eprintln!("usage: challenge_gen --kind koblitz|binary|prime|all --bits N[,N...] [--count K]");
            eprintln!("                     [--seed S] [--min-n-bits N] [--out FILE] [--secrets FILE]");
            std::process::exit(2);
        }
    };
    if bits_list.is_empty() || bits_list.iter().any(|&b| b < 3) {
        eprintln!("usage: challenge_gen --kind koblitz|binary|prime|all --bits N[,N...] [--count K]");
        eprintln!("                     [--seed S] [--min-n-bits N] [--out FILE] [--secrets FILE]");
        std::process::exit(2);
    }

    let mut rng = Rng::new(seed);
    let mut public = Vec::new();
    let mut private = Vec::new();
    for &bits in &bits_list {
        let min_n_bits = min_n_bits.unwrap_or(bits.saturating_sub(4).max(2));
        for &k in &kinds {
            for i in 0..count {
                let (inst, k_sec) = generate(k, bits, seed + i as u64, min_n_bits, &mut rng);
                eprintln!(
                    "{}: kind={} bits={} n_bits={} h={}",
                    inst.id,
                    inst.field_kind,
                    inst.bits,
                    inst.n.bit_len(),
                    inst.h.low_window(0, 64)
                );
                public.push(instance_json(&inst));
                private.push(format!(
                    "  {{\n    \"id\": \"{}\",\n    \"secret_k\": \"{}\"\n  }}",
                    inst.id,
                    to_hex(&k_sec)
                ));
            }
        }
    }
    let public_doc = format!("[\n{}\n]\n", public.join(",\n"));
    match out {
        Some(path) => std::fs::write(&path, &public_doc).expect("write --out"),
        None => print!("{public_doc}"),
    }
    if let Some(path) = secrets {
        std::fs::write(&path, format!("[\n{}\n]\n", private.join(",\n"))).expect("write --secrets");
    }
}
