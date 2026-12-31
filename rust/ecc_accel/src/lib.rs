//! Zero-dependency (`std`-only) native Rust cryptographic & batch-ingestion accelerator
//! for `ecc-challenges` Protocol 2 verification, point-index extraction, and `eccpool` replay.
//!
//! Covers arbitrary prime-field (`y^2 = x^3 + a*x + b mod p`) and binary-field
//! (`y^2 + x*y = x^3 + a*x^2 + b` over `GF(2^m)`) curves up to 511 bits using
//! stack-allocated `[u64; 8]` fixed-width limbs, CIOS Montgomery multiplication,
//! hardware/portable 64x64 carryless polynomial multiplication (`PMULL` / `PCLMULQDQ`),
//! Jacobian / Lopez-Dahab projective coordinates, Joint 3-bit Comb fixed-base tables,
//! and embedded FIPS 180-4 SHA-256 + FIPS 202 SHAKE-256.

#![allow(
    clippy::missing_safety_doc,
    clippy::too_many_arguments,
    clippy::needless_range_loop,
    clippy::manual_is_multiple_of,
    clippy::manual_div_ceil
)]

use std::cmp::Ordering;
use std::collections::HashSet;
use std::slice;
use std::sync::{Arc, OnceLock, RwLock};

pub const MAX_TRAIL_STEPS: u64 = 1u64 << 48;

// Phase 1 (decode / check_record) error codes
pub const ERR_TRAIL_STEPS: i32 = 1;
pub const ERR_COORD_RANGE: i32 = 2;
pub const ERR_SCALAR_RANGE: i32 = 3;
pub const ERR_V5_OFF_CURVE: i32 = 4;
pub const ERR_DP_PREDICATE: i32 = 5;
pub const ERR_V4_SIGN: i32 = 6;
pub const ERR_V5_REP: i32 = 7;

// Phase 2 (algebraic & trail verification) error codes
pub const ERR_NOT_ON_CURVE: i32 = 8;
pub const ERR_NOT_AG_BQ: i32 = 9;
pub const ERR_TRAIL_B: i32 = 10;
pub const ERR_TRAIL_EXHAUSTED: i32 = 11;

// ============================================================================
// 512-bit fixed-width unsigned integer (little-endian 64-bit limbs)
// ============================================================================

#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, Default)]
pub struct U512(pub [u64; 8]);

impl U512 {
    pub const ZERO: Self = Self([0; 8]);
    pub const ONE: Self = Self([1, 0, 0, 0, 0, 0, 0, 0]);

    #[inline]
    pub fn is_zero(&self) -> bool {
        (self.0[0] | self.0[1] | self.0[2] | self.0[3] | self.0[4] | self.0[5] | self.0[6] | self.0[7]) == 0
    }

    #[inline]
    pub fn bit_len(&self) -> usize {
        for i in (0..8).rev() {
            if self.0[i] != 0 {
                return i * 64 + (64 - self.0[i].leading_zeros() as usize);
            }
        }
        0
    }

    #[inline]
    pub fn bit(&self, idx: usize) -> bool {
        if idx >= 512 {
            return false;
        }
        ((self.0[idx >> 6] >> (idx & 63)) & 1) != 0
    }

    #[inline]
    pub fn low_window(&self, shift: usize, width: usize) -> u64 {
        if width == 0 {
            return 0;
        }
        let mask = if width >= 64 { u64::MAX } else { (1u64 << width) - 1 };
        let word = shift >> 6;
        let bit = shift & 63;
        if word >= 8 {
            return 0;
        }
        let mut val = self.0[word] >> bit;
        if bit != 0 && word + 1 < 8 {
            val |= self.0[word + 1] << (64 - bit);
        }
        val & mask
    }

    #[inline]
    pub fn shr_small(&mut self, bits: usize) {
        debug_assert!(bits > 0 && bits < 64);
        for i in 0..7 {
            self.0[i] = (self.0[i] >> bits) | (self.0[i + 1] << (64 - bits));
        }
        self.0[7] >>= bits;
    }

    pub fn from_be_bytes(bytes: &[u8]) -> Option<Self> {
        // Strip leading zeros if caller passed padded slice, but cap value at 512 bits.
        let mut start = 0;
        while start < bytes.len() && bytes[start] == 0 {
            start += 1;
        }
        let trimmed = &bytes[start..];
        if trimmed.len() > 64 {
            return None;
        }
        let mut limbs = [0u64; 8];
        let n = trimmed.len();
        for (idx, &b) in trimmed.iter().rev().enumerate() {
            limbs[idx >> 3] |= (b as u64) << ((idx & 7) * 8);
        }
        let _ = n;
        Some(Self(limbs))
    }

    #[inline]
    pub fn to_be_bytes(&self, width: usize, out: &mut [u8]) {
        debug_assert!(out.len() >= width);
        for i in 0..width {
            let byte_idx = width - 1 - i;
            let limb = byte_idx >> 3;
            let shift = (byte_idx & 7) * 8;
            out[i] = if limb < 8 {
                ((self.0[limb] >> shift) & 0xFF) as u8
            } else {
                0
            };
        }
    }

    #[inline]
    pub fn cmp_ct(&self, other: &Self) -> Ordering {
        for i in (0..8).rev() {
            if self.0[i] != other.0[i] {
                return if self.0[i] < other.0[i] {
                    Ordering::Less
                } else {
                    Ordering::Greater
                };
            }
        }
        Ordering::Equal
    }

    #[inline]
    pub fn add_raw(&self, other: &Self) -> (Self, u64) {
        let mut out = [0u64; 8];
        let mut carry = 0u64;
        for i in 0..8 {
            let s = (self.0[i] as u128) + (other.0[i] as u128) + (carry as u128);
            out[i] = s as u64;
            carry = (s >> 64) as u64;
        }
        (Self(out), carry)
    }

    #[inline]
    pub fn sub_raw(&self, other: &Self) -> (Self, u64) {
        let mut out = [0u64; 8];
        let mut borrow = 0u64;
        for i in 0..8 {
            let (d1, b1) = self.0[i].overflowing_sub(other.0[i]);
            let (d2, b2) = d1.overflowing_sub(borrow);
            out[i] = d2;
            borrow = (b1 as u64) + (b2 as u64);
        }
        (Self(out), borrow)
    }

    #[inline]
    pub fn add_mod(&self, other: &Self, m: &Self) -> Self {
        let (sum, carry) = self.add_raw(other);
        if carry != 0 || sum.cmp_ct(m) != Ordering::Less {
            sum.sub_raw(m).0
        } else {
            sum
        }
    }

    #[inline]
    pub fn sub_mod(&self, other: &Self, m: &Self) -> Self {
        if self.cmp_ct(other) != Ordering::Less {
            self.sub_raw(other).0
        } else {
            let diff = other.sub_raw(self).0;
            m.sub_raw(&diff).0
        }
    }

    #[inline]
    pub fn neg_mod(&self, m: &Self) -> Self {
        if self.is_zero() {
            Self::ZERO
        } else {
            m.sub_raw(self).0
        }
    }

    pub fn rem_general(&self, m: &Self) -> Self {
        debug_assert!(!m.is_zero());
        if self.cmp_ct(m) == Ordering::Less {
            return *self;
        }
        let mut rem = Self::ZERO;
        for bit in (0..self.bit_len()).rev() {
            // rem = (rem << 1) | self.bit(bit)
            let mut carry = if self.bit(bit) { 1u64 } else { 0u64 };
            for i in 0..8 {
                let next = rem.0[i] >> 63;
                rem.0[i] = (rem.0[i] << 1) | carry;
                carry = next;
            }
            if carry != 0 || rem.cmp_ct(m) != Ordering::Less {
                rem = rem.sub_raw(m).0;
            }
        }
        rem
    }

    #[inline]
    pub fn xor(&self, other: &Self) -> Self {
        Self([
            self.0[0] ^ other.0[0],
            self.0[1] ^ other.0[1],
            self.0[2] ^ other.0[2],
            self.0[3] ^ other.0[3],
            self.0[4] ^ other.0[4],
            self.0[5] ^ other.0[5],
            self.0[6] ^ other.0[6],
            self.0[7] ^ other.0[7],
        ])
    }
}

impl PartialOrd for U512 {
    #[inline]
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for U512 {
    #[inline]
    fn cmp(&self, other: &Self) -> Ordering {
        self.cmp_ct(other)
    }
}

// ============================================================================
// FIPS 180-4 SHA-256 & FIPS 202 SHAKE-256 (std-only)
// ============================================================================

const SHA256_K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
];

#[inline]
fn sha256_compress(state: &mut [u32; 8], block: &[u8; 64]) {
    let mut w = [0u32; 64];
    for i in 0..16 {
        w[i] = u32::from_be_bytes([
            block[4 * i],
            block[4 * i + 1],
            block[4 * i + 2],
            block[4 * i + 3],
        ]);
    }
    for i in 16..64 {
        let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
        let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
        w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
    }
    let [mut a, mut b, mut c, mut d, mut e, mut f, mut g, mut h] = *state;
    for i in 0..64 {
        let s1 = e.rotate_right(6) ^ e.rotate_right(11) ^ e.rotate_right(25);
        let ch = (e & f) ^ ((!e) & g);
        let temp1 = h.wrapping_add(s1).wrapping_add(ch).wrapping_add(SHA256_K[i]).wrapping_add(w[i]);
        let s0 = a.rotate_right(2) ^ a.rotate_right(13) ^ a.rotate_right(22);
        let maj = (a & b) ^ (a & c) ^ (b & c);
        let temp2 = s0.wrapping_add(maj);
        h = g;
        g = f;
        f = e;
        e = d.wrapping_add(temp1);
        d = c;
        c = b;
        b = a;
        a = temp1.wrapping_add(temp2);
    }
    state[0] = state[0].wrapping_add(a);
    state[1] = state[1].wrapping_add(b);
    state[2] = state[2].wrapping_add(c);
    state[3] = state[3].wrapping_add(d);
    state[4] = state[4].wrapping_add(e);
    state[5] = state[5].wrapping_add(f);
    state[6] = state[6].wrapping_add(g);
    state[7] = state[7].wrapping_add(h);
}

pub fn sha256(data: &[u8]) -> [u8; 32] {
    let mut state: [u32; 8] = [
        0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
        0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ];
    let mut chunks = data.chunks_exact(64);
    for chunk in &mut chunks {
        let block: &[u8; 64] = chunk.try_into().unwrap();
        sha256_compress(&mut state, block);
    }
    let rem = chunks.remainder();
    let bit_len = (data.len() as u64) * 8;
    let mut block = [0u8; 64];
    block[..rem.len()].copy_from_slice(rem);
    block[rem.len()] = 0x80;
    if rem.len() >= 56 {
        sha256_compress(&mut state, &block);
        block = [0u8; 64];
    }
    block[56..64].copy_from_slice(&bit_len.to_be_bytes());
    sha256_compress(&mut state, &block);

    let mut out = [0u8; 32];
    for (i, &word) in state.iter().enumerate() {
        out[4 * i..4 * i + 4].copy_from_slice(&word.to_be_bytes());
    }
    out
}

const KECCAK_RC: [u64; 24] = [
    0x0000000000000001, 0x0000000000008082, 0x800000000000808a, 0x8000000080008000,
    0x000000000000808b, 0x0000000080000001, 0x8000000080008081, 0x8000000000008009,
    0x000000000000008a, 0x0000000000000088, 0x0000000080008009, 0x000000008000000a,
    0x000000008000808b, 0x800000000000008b, 0x8000000000008089, 0x8000000000008003,
    0x8000000000008002, 0x8000000000000080, 0x000000000000800a, 0x800000008000000a,
    0x8000000080008081, 0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
];

#[inline]
fn keccak_f1600(st: &mut [u64; 25]) {
    for &rc in &KECCAK_RC {
        let mut c = [0u64; 5];
        for x in 0..5 {
            c[x] = st[x] ^ st[x + 5] ^ st[x + 10] ^ st[x + 15] ^ st[x + 20];
        }
        for x in 0..5 {
            let d = c[(x + 4) % 5] ^ c[(x + 1) % 5].rotate_left(1);
            st[x] ^= d;
            st[x + 5] ^= d;
            st[x + 10] ^= d;
            st[x + 15] ^= d;
            st[x + 20] ^= d;
        }
        let mut x = 1usize;
        let mut y = 0usize;
        let mut cur = st[1];
        for t in 0..24 {
            let ny = (2 * x + 3 * y) % 5;
            let nx = y;
            let idx = nx + 5 * ny;
            let rot = (((t + 1) * (t + 2)) / 2) as u32 % 64;
            let tmp = st[idx];
            st[idx] = cur.rotate_left(rot);
            cur = tmp;
            x = nx;
            y = ny;
        }
        for row in (0..25).step_by(5) {
            let r0 = st[row];
            let r1 = st[row + 1];
            let r2 = st[row + 2];
            let r3 = st[row + 3];
            let r4 = st[row + 4];
            st[row] = r0 ^ ((!r1) & r2);
            st[row + 1] = r1 ^ ((!r2) & r3);
            st[row + 2] = r2 ^ ((!r3) & r4);
            st[row + 3] = r3 ^ ((!r4) & r0);
            st[row + 4] = r4 ^ ((!r0) & r1);
        }
        st[0] ^= rc;
    }
}

pub fn shake256(input: &[u8], out: &mut [u8]) {
    const RATE: usize = 136;
    let mut st = [0u64; 25];
    let mut chunks = input.chunks_exact(RATE);
    for chunk in &mut chunks {
        for i in 0..17 {
            let word = u64::from_le_bytes(chunk[8 * i..8 * i + 8].try_into().unwrap());
            st[i] ^= word;
        }
        keccak_f1600(&mut st);
    }
    let rem = chunks.remainder();
    let mut block = [0u8; RATE];
    block[..rem.len()].copy_from_slice(rem);
    block[rem.len()] ^= 0x1F;
    block[RATE - 1] ^= 0x80;
    for i in 0..17 {
        let word = u64::from_le_bytes(block[8 * i..8 * i + 8].try_into().unwrap());
        st[i] ^= word;
    }
    keccak_f1600(&mut st);

    let mut written = 0usize;
    while written < out.len() {
        let take = (out.len() - written).min(RATE);
        let mut buf = [0u8; RATE];
        for i in 0..17 {
            buf[8 * i..8 * i + 8].copy_from_slice(&st[i].to_le_bytes());
        }
        out[written..written + take].copy_from_slice(&buf[..take]);
        written += take;
        if written < out.len() {
            keccak_f1600(&mut st);
        }
    }
}

/// Exact match to `codec.derive_scalar(domain, order, nonzero=...)`.
pub fn derive_scalar(domain: &[u8], order: &U512, nonzero: bool) -> Option<U512> {
    let obits = order.bit_len();
    if obits == 0 || obits > 512 {
        return None;
    }
    let width = (obits + 7) / 8;
    let top_rem = obits & 7;
    let top_mask: u8 = if top_rem == 0 { 0xFF } else { (1u8 << top_rem) - 1 };

    let mut msg = Vec::with_capacity(domain.len() + 4);
    msg.extend_from_slice(domain);
    msg.extend_from_slice(&[0u8; 4]);
    let dlen = domain.len();

    let mut digest = [0u8; 64];
    for counter in 0u32..(1u32 << 16) {
        msg[dlen..dlen + 4].copy_from_slice(&counter.to_be_bytes());
        shake256(&msg, &mut digest[..width]);
        digest[0] &= top_mask;
        if let Some(val) = U512::from_be_bytes(&digest[..width]) {
            if val < *order && (!nonzero || !val.is_zero()) {
                return Some(val);
            }
        }
    }
    None
}

// ============================================================================
// Prime Field Context: CIOS Montgomery Multiplication over 1..=8 limbs
// ============================================================================

#[derive(Clone, Debug)]
pub struct FpCtx {
    pub p: U512,
    pub p_minus_2: U512,
    pub half_p_minus_1: U512,
    pub limbs: usize,
    pub n0_inv: u64,
    pub r_one: U512,
    pub r2: U512,
}

impl FpCtx {
    pub fn new(p: U512) -> Option<Self> {
        let bits = p.bit_len();
        if !(3..=511).contains(&bits) || (p.0[0] & 1) == 0 {
            return None;
        }
        let limbs = (bits + 63) / 64;
        // Compute -p[0]^{-1} mod 2^64 via Newton-Raphson
        let p0 = p.0[0];
        let mut inv = 1u64;
        for _ in 0..6 {
            inv = inv.wrapping_mul(2u64.wrapping_sub(p0.wrapping_mul(inv)));
        }
        let n0_inv = inv.wrapping_neg();

        // Compute R mod p = 2^(64*limbs) mod p and R^2 mod p = 2^(128*limbs) mod p
        let mut r_one = U512::ONE;
        for _ in 0..(64 * limbs) {
            r_one = r_one.add_mod(&r_one, &p);
        }
        let mut r2 = r_one;
        for _ in 0..(64 * limbs) {
            r2 = r2.add_mod(&r2, &p);
        }

        let p_minus_2 = p.sub_raw(&U512([2, 0, 0, 0, 0, 0, 0, 0])).0;
        let mut half_p_minus_1 = p.sub_raw(&U512::ONE).0;
        half_p_minus_1.shr_small(1);

        let ctx = Self {
            p,
            p_minus_2,
            half_p_minus_1,
            limbs,
            n0_inv,
            r_one,
            r2,
        };
        if !ctx.is_probable_prime() {
            return None;
        }
        Some(ctx)
    }

    #[inline]
    pub fn to_mont(&self, x: &U512) -> U512 {
        self.mul(x, &self.r2)
    }

    #[inline]
    pub fn from_mont(&self, x: &U512) -> U512 {
        self.mul(x, &U512::ONE)
    }

    #[inline]
    pub fn add(&self, a: &U512, b: &U512) -> U512 {
        a.add_mod(b, &self.p)
    }

    #[inline]
    pub fn sub(&self, a: &U512, b: &U512) -> U512 {
        a.sub_mod(b, &self.p)
    }

    #[inline]
    pub fn neg(&self, a: &U512) -> U512 {
        a.neg_mod(&self.p)
    }

    #[inline]
    pub fn dbl(&self, a: &U512) -> U512 {
        a.add_mod(a, &self.p)
    }

    /// CIOS Montgomery multiplication: returns `a * b * R^{-1} mod p`.
    #[inline]
    pub fn mul(&self, a: &U512, b: &U512) -> U512 {
        let l = self.limbs;
        if l == 1 {
            // Single-limb Montgomery (CIOS unrolled): 2 u128 multiplies and
            // one conditional subtract, no 8-limb U512 traffic.
            let p0 = self.p.0[0];
            let t = a.0[0] as u128 * b.0[0] as u128;
            let m = (t as u64).wrapping_mul(self.n0_inv);
            let (s, carry) = t.overflowing_add(m as u128 * p0 as u128);
            let mut r = (s >> 64) as u64;
            if carry || r >= p0 {
                r = r.wrapping_sub(p0);
            }
            return U512([r, 0, 0, 0, 0, 0, 0, 0]);
        }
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
            let mut carry2 = ((t[0] as u128) + m * (self.p.0[0] as u128)) >> 64;
            for j in 1..l {
                let prod = m * (self.p.0[j] as u128) + (t[j] as u128) + carry2;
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
        if t[l] != 0 || out >= self.p {
            out.sub_raw(&self.p).0
        } else {
            out
        }
    }

    #[inline]
    pub fn sqr(&self, a: &U512) -> U512 {
        self.mul(a, a)
    }

    pub fn pow_mont(&self, base_mont: &U512, exp: &U512) -> U512 {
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

    /// Modular inverse in Montgomery domain (`(a * R)^{-1} * R^2 = a^{-1} * R mod p`).
    pub fn inv_mont(&self, a_mont: &U512) -> Option<U512> {
        if a_mont.is_zero() {
            return None;
        }
        Some(self.pow_mont(a_mont, &self.p_minus_2))
    }

    fn is_probable_prime(&self) -> bool {
        const BASES: [u64; 12] = [2, 3, 5, 7, 11, 13, 17, 19, 23, 29, 31, 37];
        if self.p < U512([5, 0, 0, 0, 0, 0, 0, 0]) {
            return false;
        }
        let mut d = self.p.sub_raw(&U512::ONE).0;
        let mut twos = 0usize;
        while (d.0[0] & 1) == 0 {
            d.shr_small(1);
            twos += 1;
        }
        let minus_one_mont = self.p.sub_raw(&self.r_one).0;
        for &b in &BASES {
            let b_u = U512([b, 0, 0, 0, 0, 0, 0, 0]);
            if self.p == b_u {
                return true;
            }
            let b_rem = b_u.rem_general(&self.p);
            if b_rem.is_zero() {
                return false;
            }
            let base_m = self.to_mont(&b_rem);
            let mut x = self.pow_mont(&base_m, &d);
            if x == self.r_one || x == minus_one_mont {
                continue;
            }
            let mut passed = false;
            for _ in 1..twos {
                x = self.sqr(&x);
                if x == minus_one_mont {
                    passed = true;
                    break;
                }
            }
            if !passed {
                return false;
            }
        }
        true
    }
}

// ============================================================================
// Binary Field Context: GF(2^m) with hardware PMULL / PCLMULQDQ + portable fallback
// ============================================================================

#[inline]
pub fn clmul64_portable(a: u64, b: u64) -> u128 {
    if a == 0 || b == 0 {
        return 0;
    }
    // 4-bit table on `a` (shifted into u128 safely without overflow)
    let a0 = a as u128;
    let a1 = a0 << 1;
    let a2 = a0 << 2;
    let a3 = a0 << 3;
    let tab: [u128; 16] = [
        0,
        a0,
        a1,
        a1 ^ a0,
        a2,
        a2 ^ a0,
        a2 ^ a1,
        a2 ^ a1 ^ a0,
        a3,
        a3 ^ a0,
        a3 ^ a1,
        a3 ^ a1 ^ a0,
        a3 ^ a2,
        a3 ^ a2 ^ a0,
        a3 ^ a2 ^ a1,
        a3 ^ a2 ^ a1 ^ a0,
    ];
    let mut out = tab[((b >> 60) & 15) as usize];
    let mut shift = 60usize;
    while shift > 0 {
        shift -= 4;
        out = (out << 4) ^ tab[((b >> shift) & 15) as usize];
    }
    out
}

#[inline]
pub fn clmul64(a: u64, b: u64) -> u128 {
    #[cfg(target_arch = "aarch64")]
    unsafe {
        return core::arch::aarch64::vmull_p64(a, b);
    }
    #[cfg(target_arch = "x86_64")]
    {
        if std::is_x86_feature_detected!("pclmulqdq") {
            unsafe {
                return clmul64_x86(a, b);
            }
        }
    }
    #[allow(unreachable_code)]
    clmul64_portable(a, b)
}

#[cfg(target_arch = "x86_64")]
#[target_feature(enable = "pclmulqdq,sse2")]
unsafe fn clmul64_x86(a: u64, b: u64) -> u128 {
    use core::arch::x86_64::{_mm_clmulepi64_si128, _mm_cvtsi128_si64, _mm_cvtsi64_si128, _mm_srli_si128};
    let va = _mm_cvtsi64_si128(a as i64);
    let vb = _mm_cvtsi64_si128(b as i64);
    let prod = _mm_clmulepi64_si128(va, vb, 0x00);
    let lo = _mm_cvtsi128_si64(prod) as u64;
    let hi = _mm_cvtsi128_si64(_mm_srli_si128(prod, 8)) as u64;
    (lo as u128) | ((hi as u128) << 64)
}

#[derive(Clone, Debug)]
pub struct Gf2mCtx {
    pub bits: usize,
    pub limbs: usize,
    pub modulus: U512,
    pub top_limb_mask: u64,
    pub sparse_shifts: Option<Vec<usize>>,
    /// Degree <= 64 fast path: T[j][v] = v*x^(bits + 8j) mod f, so reducing a
    /// <2^128 product is eight table lookups instead of a bit-at-a-time loop.
    /// For 64 < bits <= 128 the same table drives a 16-window reduction of a
    /// <2^256 product; only windows the degree actually reaches are built.
    narrow_reduce: Option<Box<[[u128; 256]; 16]>>,
}

impl Gf2mCtx {
    pub fn new(bits: usize, modulus: U512) -> Option<Self> {
        if !(2..=511).contains(&bits) {
            return None;
        }
        if (modulus.0[0] & 1) == 0 || modulus.bit_len() != bits + 1 {
            return None;
        }
        let limbs = (bits + 63) / 64;
        let rem_bits = bits & 63;
        // For rem_bits == 0 the top limb holds only high bits, so the mask is
        // zero; u64::MAX would make has_high_bits/clear miss them entirely.
        let top_limb_mask = if rem_bits == 0 { 0 } else { (1u64 << rem_bits) - 1 };

        // Extract r(x) = modulus ^ (1 << bits)
        let mut r = modulus;
        r.0[bits >> 6] ^= 1u64 << (bits & 63);
        let mut shifts = Vec::new();
        for s in 0..bits {
            if r.bit(s) {
                shifts.push(s);
            }
        }
        let sparse_shifts = if shifts.len() <= 12 { Some(shifts) } else { None };
        let narrow_reduce = if bits <= 128 {
            // f128 holds the low 128 bits of f; when bits = 128 the x^128
            // term lives in limb 2, so f128 is exactly r = f - x^128 and the
            // shift-reduce below stays inside u128.
            let f128 = modulus.0[0] as u128 | ((modulus.0[1] as u128) << 64);
            let mut t = Box::new([[0u128; 256]; 16]);
            // Window j covers product bits [bits + 8j, bits + 8j + 8); the
            // product degree is at most 2*bits - 2.
            let windows = (bits - 2).div_ceil(8).min(15) + 1;
            for v in 1..256u128 {
                // T[0][v] = v*x^bits mod f: shift-reduce `bits` times.
                let mut acc = v;
                for _ in 0..bits {
                    let top = (acc >> (bits - 1)) & 1;
                    acc <<= 1;
                    if top == 1 {
                        acc ^= f128;
                    }
                }
                t[0][v as usize] = acc;
                // T[j][v] = T[j-1][v]*x^8 mod f.
                for j in 1..windows {
                    let mut acc = t[j - 1][v as usize];
                    for _ in 0..8 {
                        let top = (acc >> (bits - 1)) & 1;
                        acc <<= 1;
                        if top == 1 {
                            acc ^= f128;
                        }
                    }
                    t[j][v as usize] = acc;
                }
            }
            Some(t)
        } else {
            None
        };
        Some(Self {
            bits,
            limbs,
            modulus,
            top_limb_mask,
            sparse_shifts,
            narrow_reduce,
        })
    }

    #[inline]
    fn has_high_bits(&self, buf: &[u64; 16]) -> bool {
        let top_word = self.bits >> 6;
        if (buf[top_word] & !self.top_limb_mask) != 0 {
            return true;
        }
        for &w in &buf[(top_word + 1)..(2 * self.limbs).min(16)] {
            if w != 0 {
                return true;
            }
        }
        false
    }

    #[inline]
    fn reduce_1024(&self, mut buf: [u64; 16]) -> U512 {
        let m = self.bits;
        let top_word = m >> 6;
        let bit_off = m & 63;
        if let Some(ref shifts) = self.sparse_shifts {
            while self.has_high_bits(&buf) {
                // Extract hi = buf >> m into U512 (degree(buf) <= 2m - 2, so hi has < m <= 511 bits)
                let mut hi = [0u64; 8];
                let max_src = (2 * self.limbs + 1).min(16);
                for dst in 0..self.limbs {
                    let src = top_word + dst;
                    if src >= max_src {
                        break;
                    }
                    let mut w = buf[src] >> bit_off;
                    if bit_off != 0 && src + 1 < 16 {
                        w |= buf[src + 1] << (64 - bit_off);
                    }
                    hi[dst] = w;
                }
                // Clear bits >= m in buf
                buf[top_word] &= self.top_limb_mask;
                for w in &mut buf[(top_word + 1)..max_src] {
                    *w = 0;
                }
                // XOR hi << s for each s in shifts
                for &s in shifts {
                    let w_off = s >> 6;
                    let b_off = s & 63;
                    if b_off == 0 {
                        for i in 0..self.limbs {
                            if hi[i] != 0 {
                                buf[i + w_off] ^= hi[i];
                            }
                        }
                    } else {
                        for i in 0..self.limbs {
                            let v = hi[i];
                            if v != 0 {
                                buf[i + w_off] ^= v << b_off;
                                buf[i + w_off + 1] ^= v >> (64 - b_off);
                            }
                        }
                    }
                }
            }
        } else {
            // General polynomial remainder fallback for arbitrary dense moduli
            loop {
                let mut deg_plus_1 = 0usize;
                for i in (0..16).rev() {
                    if buf[i] != 0 {
                        deg_plus_1 = i * 64 + (64 - buf[i].leading_zeros() as usize);
                        break;
                    }
                }
                if deg_plus_1 <= m {
                    break;
                }
                let shift = deg_plus_1 - 1 - m;
                let w_off = shift >> 6;
                let b_off = shift & 63;
                if b_off == 0 {
                    for i in 0..=top_word {
                        buf[i + w_off] ^= self.modulus.0[i];
                    }
                } else {
                    for i in 0..=top_word {
                        let v = self.modulus.0[i];
                        buf[i + w_off] ^= v << b_off;
                        if i + w_off + 1 < 16 {
                            buf[i + w_off + 1] ^= v >> (64 - b_off);
                        }
                    }
                }
            }
        }
        let mut out = U512::ZERO;
        out.0[..self.limbs].copy_from_slice(&buf[..self.limbs]);
        out
    }

    #[inline]
    fn mul_narrow(&self, a: &U512, b: &U512) -> U512 {
        let m = self.bits;
        let table = self.narrow_reduce.as_ref().expect("narrow table");
        if m <= 64 {
            let prod = clmul64(a.0[0], b.0[0]);
            let lo_mask = (1u128 << m) - 1;
            let hi = prod >> m;
            let mut acc = prod & lo_mask;
            for j in (0..8).rev() {
                let v = ((hi >> (8 * j)) & 0xff) as usize;
                if v != 0 {
                    acc ^= table[j][v];
                }
            }
            return U512([acc as u64, (acc >> 64) as u64, 0, 0, 0, 0, 0, 0]);
        }
        // 64 < m <= 128: full 256-bit product, then 16 windows. Partial
        // products combine with XOR (polynomial coefficients are in GF(2),
        // no carries).
        let p0 = clmul64(a.0[0], b.0[0]);
        let p1a = clmul64(a.0[0], b.0[1]);
        let p1b = clmul64(a.0[1], b.0[0]);
        let p2 = clmul64(a.0[1], b.0[1]);
        let prod = [
            p0 as u64,
            (p0 >> 64) as u64 ^ p1a as u64 ^ p1b as u64,
            (p1a >> 64) as u64 ^ (p1b >> 64) as u64 ^ p2 as u64,
            (p2 >> 64) as u64,
        ];
        // extract window bytes above bit m, then fold
        let mut acc = [0u64; 2];
        acc[0] = prod[0];
        acc[1] = if m == 128 { prod[1] } else { prod[1] & ((1u64 << (m - 64)) - 1) };
        for j in (0..16).rev() {
            let pos = m + 8 * j;
            if pos >= 2 * m - 1 {
                continue;
            }
            let v = ((prod[pos / 64] >> (pos % 64)) as u8)
                | if pos % 64 > 56 && pos / 64 + 1 < 4 {
                    (prod[pos / 64 + 1] << (64 - pos % 64)) as u8
                } else {
                    0
                };
            if v != 0 {
                let t = table[j][v as usize];
                acc[0] ^= t as u64;
                acc[1] ^= (t >> 64) as u64;
            }
        }
        U512([acc[0], acc[1], 0, 0, 0, 0, 0, 0])
    }

    pub fn mul(&self, a: &U512, b: &U512) -> U512 {
        if self.bits <= 128 {
            return self.mul_narrow(a, b);
        }
        let l = self.limbs;
        let mut prod = [0u64; 16];
        for i in 0..l {
            let ai = a.0[i];
            if ai == 0 {
                continue;
            }
            for j in 0..l {
                let bj = b.0[j];
                if bj != 0 {
                    let p = clmul64(ai, bj);
                    prod[i + j] ^= p as u64;
                    prod[i + j + 1] ^= (p >> 64) as u64;
                }
            }
        }
        self.reduce_1024(prod)
    }

    #[inline]
    pub fn sqr(&self, a: &U512) -> U512 {
        if self.bits <= 128 {
            return self.mul_narrow(a, a);
        }
        let l = self.limbs;
        let mut prod = [0u64; 16];
        for i in 0..l {
            let ai = a.0[i];
            if ai != 0 {
                let p = clmul64(ai, ai);
                prod[2 * i] = p as u64;
                prod[2 * i + 1] = (p >> 64) as u64;
            }
        }
        self.reduce_1024(prod)
    }

    /// Extended binary polynomial GCD inverse in `GF(2^m)`.
    pub fn inv(&self, a: &U512) -> Option<U512> {
        if a.is_zero() {
            return None;
        }
        if self.bits <= 63 {
            return self.inv_narrow(a);
        }
        if self.bits <= 128 {
            // a^(2^m - 2): about 1.5m narrow multiplies, no wide EGCD.
            let mut exp = U512::ZERO;
            exp.0[self.bits >> 6] = 1u64 << (self.bits & 63);
            exp = exp.sub_raw(&U512([2, 0, 0, 0, 0, 0, 0, 0])).0;
            let mut acc = U512::ONE;
            for i in (0..exp.bit_len()).rev() {
                acc = self.mul_narrow(&acc, &acc);
                if exp.bit(i) {
                    acc = self.mul_narrow(&acc, a);
                }
            }
            return Some(acc);
        }
        let mut u = *a;
        let mut v = self.modulus;
        let mut g1 = U512::ONE;
        let mut g2 = U512::ZERO;

        while u != U512::ONE {
            if u.is_zero() {
                return None;
            }
            let mut du = u.bit_len();
            let mut dv = v.bit_len();
            if du < dv {
                core::mem::swap(&mut u, &mut v);
                core::mem::swap(&mut g1, &mut g2);
                core::mem::swap(&mut du, &mut dv);
            }
            let shift = du - dv;
            let w_off = shift >> 6;
            let b_off = shift & 63;
            if b_off == 0 {
                for i in 0..(8 - w_off) {
                    u.0[i + w_off] ^= v.0[i];
                    g1.0[i + w_off] ^= g2.0[i];
                }
            } else {
                for i in 0..(8 - w_off) {
                    u.0[i + w_off] ^= v.0[i] << b_off;
                    g1.0[i + w_off] ^= g2.0[i] << b_off;
                    if i + w_off + 1 < 8 {
                        u.0[i + w_off + 1] ^= v.0[i] >> (64 - b_off);
                        g1.0[i + w_off + 1] ^= g2.0[i] >> (64 - b_off);
                    }
                }
            }
        }
        // g1 already has degree < bits (since deg(modulus) = bits and u started with deg < bits),
        // but reduce just in case.
        let mut buf = [0u64; 16];
        buf[..8].copy_from_slice(&g1.0);
        Some(self.reduce_1024(buf))
    }

    /// Narrow (degree <= 64) inverse: same almost-inverse EGCD on u128 limbs.
    #[inline]
    fn inv_narrow(&self, a: &U512) -> Option<U512> {
        let modulus = self.modulus.0[0] as u128 | ((self.modulus.0[1] as u128) << 64);
        let mut u = a.0[0] as u128 | ((a.0[1] as u128) << 64);
        let mut v = modulus;
        let (mut g1, mut g2) = (1u128, 0u128);
        while u != 1 {
            if u == 0 {
                return None;
            }
            let mut du = 128 - u.leading_zeros() as usize;
            let mut dv = 128 - v.leading_zeros() as usize;
            if du < dv {
                core::mem::swap(&mut u, &mut v);
                core::mem::swap(&mut g1, &mut g2);
                core::mem::swap(&mut du, &mut dv);
            }
            let shift = du - dv;
            u ^= v << shift;
            g1 ^= g2 << shift;
        }
        // g1 may have degree >= bits; reduce.
        let m = self.bits;
        for i in (m..128).rev() {
            if (g1 >> i) & 1 == 1 {
                g1 ^= modulus << (i - m);
            }
        }
        Some(U512([g1 as u64, (g1 >> 64) as u64, 0, 0, 0, 0, 0, 0]))
    }
}

// ============================================================================
// Unified Elliptic Curve Context (Prime Jacobian & Binary Lopez-Dahab + Comb3)
// ============================================================================

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct AffinePt {
    pub x: U512,
    pub y: U512,
}

#[derive(Clone, Copy, Debug)]
pub struct ProjPt {
    pub x: U512,
    pub y: U512,
    pub z: U512,
}

#[allow(clippy::large_enum_variant)]
pub enum FieldImpl {
    /// Coordinates in `AffinePt` / `ProjPt` inside `Prime` are stored in Montgomery form!
    Prime {
        fp: FpCtx,
        a_m: U512,
        b_m: U512,
    },
    /// Coordinates in `Binary` are canonical bit-polynomials `< 2^bits`.
    Binary {
        gf: Gf2mCtx,
        a: U512,
        b: U512,
    },
}

pub struct CurveCtx {
    pub bits: usize,
    pub coord_limit: U512,
    pub n: U512,
    pub field: FieldImpl,
    pub g_internal: AffinePt,
    pub q_internal: AffinePt,
    pub comb3: Vec<[Option<AffinePt>; 64]>,
}

impl CurveCtx {
    pub fn new(
        is_binary: bool,
        bits: usize,
        modulus: U512,
        a: U512,
        b: U512,
        n: U512,
        g_raw: AffinePt,
        q_raw: AffinePt,
    ) -> Option<Self> {
        if n < U512([2, 0, 0, 0, 0, 0, 0, 0]) || n.bit_len() > 511 {
            return None;
        }
        let (field, coord_limit, g_internal, q_internal) = if !is_binary {
            let fp = FpCtx::new(modulus)?;
            if fp.p.bit_len() != bits {
                return None;
            }
            if a >= modulus || b >= modulus || g_raw.x >= modulus || g_raw.y >= modulus || q_raw.x >= modulus || q_raw.y >= modulus {
                return None;
            }
            let a_m = fp.to_mont(&a);
            let b_m = fp.to_mont(&b);
            let gi = AffinePt {
                x: fp.to_mont(&g_raw.x),
                y: fp.to_mont(&g_raw.y),
            };
            let qi = AffinePt {
                x: fp.to_mont(&q_raw.x),
                y: fp.to_mont(&q_raw.y),
            };
            (FieldImpl::Prime { fp, a_m, b_m }, modulus, gi, qi)
        } else {
            let gf = Gf2mCtx::new(bits, modulus)?;
            let mut lim = U512::ZERO;
            lim.0[bits >> 6] = 1u64 << (bits & 63);
            if a >= lim || b >= lim || g_raw.x >= lim || g_raw.y >= lim || q_raw.x >= lim || q_raw.y >= lim {
                return None;
            }
            (FieldImpl::Binary { gf, a, b }, lim, g_raw, q_raw)
        };

        let mut ctx = Self {
            bits,
            coord_limit,
            n,
            field,
            g_internal,
            q_internal,
            comb3: Vec::new(),
        };
        if !ctx.on_curve_internal(&g_internal) || !ctx.on_curve_internal(&q_internal) {
            return None;
        }
        ctx.comb3 = ctx.build_comb3();
        Some(ctx)
    }

    #[inline]
    pub fn to_internal_pt(&self, raw: &AffinePt) -> AffinePt {
        match &self.field {
            FieldImpl::Prime { fp, .. } => AffinePt {
                x: fp.to_mont(&raw.x),
                y: fp.to_mont(&raw.y),
            },
            FieldImpl::Binary { .. } => *raw,
        }
    }

    #[inline]
    pub fn from_internal_pt(&self, pt: &AffinePt) -> AffinePt {
        match &self.field {
            FieldImpl::Prime { fp, .. } => AffinePt {
                x: fp.from_mont(&pt.x),
                y: fp.from_mont(&pt.y),
            },
            FieldImpl::Binary { .. } => *pt,
        }
    }

    #[inline]
    pub fn one_z(&self) -> U512 {
        match &self.field {
            FieldImpl::Prime { fp, .. } => fp.r_one,
            FieldImpl::Binary { .. } => U512::ONE,
        }
    }

    #[inline]
    pub fn on_curve_internal(&self, pt: &AffinePt) -> bool {
        match &self.field {
            FieldImpl::Prime { fp, a_m, b_m } => {
                let x2 = fp.sqr(&pt.x);
                let x3 = fp.mul(&x2, &pt.x);
                let ax = fp.mul(a_m, &pt.x);
                let rhs = fp.add(&fp.add(&x3, &ax), b_m);
                fp.sqr(&pt.y) == rhs
            }
            FieldImpl::Binary { gf, a, b } => {
                let xx = gf.sqr(&pt.x);
                let ax2 = if a.is_zero() {
                    U512::ZERO
                } else if *a == U512::ONE {
                    xx
                } else {
                    gf.mul(a, &xx)
                };
                let lhs = gf.sqr(&pt.y).xor(&gf.mul(&pt.x, &pt.y));
                let rhs = gf.mul(&xx, &pt.x).xor(&ax2).xor(b);
                lhs == rhs
            }
        }
    }

    #[inline]
    pub fn on_curve_raw(&self, raw: &AffinePt) -> bool {
        if raw.x >= self.coord_limit || raw.y >= self.coord_limit {
            return false;
        }
        let internal = self.to_internal_pt(raw);
        self.on_curve_internal(&internal)
    }

    #[inline]
    pub fn proj_double(&self, p_opt: Option<ProjPt>) -> Option<ProjPt> {
        let p = p_opt?;
        match &self.field {
            FieldImpl::Prime { fp, a_m, .. } => {
                if p.y.is_zero() {
                    return None;
                }
                let yy = fp.sqr(&p.y);
                let yyyy = fp.sqr(&yy);
                let x_yy = fp.mul(&p.x, &yy);
                let s = fp.dbl(&fp.dbl(&x_yy));
                let x2 = fp.sqr(&p.x);
                let three_x2 = fp.add(&fp.dbl(&x2), &x2);
                let (m, z3) = if p.z == fp.r_one {
                    (fp.add(&three_x2, a_m), fp.dbl(&p.y))
                } else {
                    let zz = fp.sqr(&p.z);
                    let zzzz = fp.sqr(&zz);
                    (
                        fp.add(&three_x2, &fp.mul(a_m, &zzzz)),
                        fp.dbl(&fp.mul(&p.y, &p.z)),
                    )
                };
                let x3 = fp.sub(&fp.sqr(&m), &fp.dbl(&s));
                let eight_yyyy = fp.dbl(&fp.dbl(&fp.dbl(&yyyy)));
                let y3 = fp.sub(&fp.mul(&m, &fp.sub(&s, &x3)), &eight_yyyy);
                Some(ProjPt { x: x3, y: y3, z: z3 })
            }
            FieldImpl::Binary { gf, a, b } => {
                if p.x.is_zero() {
                    return None;
                }
                let t = gf.sqr(&p.x);
                let (z3, c) = if p.z == U512::ONE {
                    (t, *b)
                } else {
                    let u = gf.sqr(&p.z);
                    (gf.mul(&t, &u), gf.mul(b, &gf.sqr(&u)))
                };
                let x3 = gf.sqr(&t).xor(&c);
                let az3 = if a.is_zero() {
                    U512::ZERO
                } else if *a == U512::ONE {
                    z3
                } else {
                    gf.mul(a, &z3)
                };
                let y3 = gf.mul(&c, &z3).xor(&gf.mul(&x3, &gf.sqr(&p.y).xor(&az3).xor(&c)));
                Some(ProjPt { x: x3, y: y3, z: z3 })
            }
        }
    }

    #[inline]
    pub fn proj_add_affine(&self, p_opt: Option<ProjPt>, q: AffinePt) -> Option<ProjPt> {
        let z_one = self.one_z();
        let Some(p) = p_opt else {
            return Some(ProjPt { x: q.x, y: q.y, z: z_one });
        };
        match &self.field {
            FieldImpl::Prime { fp, .. } => {
                if p.z == fp.r_one {
                    let h = fp.sub(&q.x, &p.x);
                    let r = fp.sub(&q.y, &p.y);
                    if h.is_zero() {
                        return if r.is_zero() { self.proj_double(Some(p)) } else { None };
                    }
                    let hh = fp.sqr(&h);
                    let hhh = fp.mul(&h, &hh);
                    let v = fp.mul(&p.x, &hh);
                    let x3 = fp.sub(&fp.sub(&fp.sqr(&r), &hhh), &fp.dbl(&v));
                    let y3 = fp.sub(&fp.mul(&r, &fp.sub(&v, &x3)), &fp.mul(&p.y, &hhh));
                    return Some(ProjPt { x: x3, y: y3, z: h });
                }
                let z1z1 = fp.sqr(&p.z);
                let u2 = fp.mul(&q.x, &z1z1);
                let s2 = fp.mul(&q.y, &fp.mul(&p.z, &z1z1));
                let h = fp.sub(&u2, &p.x);
                let r = fp.sub(&s2, &p.y);
                if h.is_zero() {
                    return if r.is_zero() {
                        self.proj_double(Some(ProjPt { x: q.x, y: q.y, z: fp.r_one }))
                    } else {
                        None
                    };
                }
                let hh = fp.sqr(&h);
                let hhh = fp.mul(&h, &hh);
                let v = fp.mul(&p.x, &hh);
                let x3 = fp.sub(&fp.sub(&fp.sqr(&r), &hhh), &fp.dbl(&v));
                let y3 = fp.sub(&fp.mul(&r, &fp.sub(&v, &x3)), &fp.mul(&p.y, &hhh));
                let z3 = fp.mul(&p.z, &h);
                Some(ProjPt { x: x3, y: y3, z: z3 })
            }
            FieldImpl::Binary { gf, a, .. } => {
                let (a_term, b_term, c_term) = if p.z == U512::ONE {
                    let at = p.y.xor(&q.y);
                    let bt = p.x.xor(&q.x);
                    if bt.is_zero() {
                        return if at.is_zero() { self.proj_double(Some(p)) } else { None };
                    }
                    (at, bt, bt)
                } else {
                    let at = p.y.xor(&gf.mul(&q.y, &gf.sqr(&p.z)));
                    let bt = p.x.xor(&gf.mul(&q.x, &p.z));
                    if bt.is_zero() {
                        return if at.is_zero() {
                            self.proj_double(Some(ProjPt { x: q.x, y: q.y, z: U512::ONE }))
                        } else {
                            None
                        };
                    }
                    (at, bt, gf.mul(&bt, &p.z))
                };
                let z3 = gf.sqr(&c_term);
                let ac = gf.mul(&a_term, &c_term);
                let b2 = gf.sqr(&b_term);
                let az3 = if a.is_zero() {
                    U512::ZERO
                } else if *a == U512::ONE {
                    z3
                } else {
                    gf.mul(a, &z3)
                };
                let x3 = gf.sqr(&a_term).xor(&ac).xor(&gf.mul(&b2, &c_term)).xor(&az3);
                let i_term = gf.mul(&q.x, &z3).xor(&x3);
                let y3 = gf.mul(&ac.xor(&z3), &i_term).xor(&gf.mul(&q.x.xor(&q.y), &gf.sqr(&z3)));
                Some(ProjPt { x: x3, y: y3, z: z3 })
            }
        }
    }

    pub fn proj_to_internal_affine(&self, p_opt: Option<ProjPt>) -> Option<AffinePt> {
        let p = p_opt?;
        match &self.field {
            FieldImpl::Prime { fp, .. } => {
                if p.z == fp.r_one {
                    return Some(AffinePt { x: p.x, y: p.y });
                }
                let zi = fp.inv_mont(&p.z)?;
                let zi2 = fp.sqr(&zi);
                Some(AffinePt {
                    x: fp.mul(&p.x, &zi2),
                    y: fp.mul(&p.y, &fp.mul(&zi2, &zi)),
                })
            }
            FieldImpl::Binary { gf, .. } => {
                if p.z == U512::ONE {
                    return Some(AffinePt { x: p.x, y: p.y });
                }
                let zi = gf.inv(&p.z)?;
                Some(AffinePt {
                    x: gf.mul(&p.x, &zi),
                    y: gf.mul(&p.y, &gf.sqr(&zi)),
                })
            }
        }
    }

    pub fn batch_to_internal_affine(&self, points: &[Option<ProjPt>]) -> Vec<Option<AffinePt>> {
        let mut out = vec![None; points.len()];
        let z_one = self.one_z();
        let mut need = Vec::with_capacity(points.len());
        let mut prefs = Vec::with_capacity(points.len());

        match &self.field {
            FieldImpl::Prime { fp, .. } => {
                let mut acc = fp.r_one;
                for (i, p_opt) in points.iter().enumerate() {
                    if let Some(p) = p_opt {
                        if p.z == z_one {
                            out[i] = Some(AffinePt { x: p.x, y: p.y });
                        } else {
                            acc = fp.mul(&acc, &p.z);
                            need.push(i);
                            prefs.push(acc);
                        }
                    }
                }
                if need.is_empty() {
                    return out;
                }
                let mut inv_acc = fp.inv_mont(&acc).unwrap();
                for k in (0..need.len()).rev() {
                    let idx = need[k];
                    let p = points[idx].unwrap();
                    let zi = if k > 0 { fp.mul(&inv_acc, &prefs[k - 1]) } else { inv_acc };
                    inv_acc = fp.mul(&inv_acc, &p.z);
                    let zi2 = fp.sqr(&zi);
                    out[idx] = Some(AffinePt {
                        x: fp.mul(&p.x, &zi2),
                        y: fp.mul(&p.y, &fp.mul(&zi2, &zi)),
                    });
                }
            }
            FieldImpl::Binary { gf, .. } => {
                let mut acc = U512::ONE;
                for (i, p_opt) in points.iter().enumerate() {
                    if let Some(p) = p_opt {
                        if p.z == z_one {
                            out[i] = Some(AffinePt { x: p.x, y: p.y });
                        } else {
                            acc = gf.mul(&acc, &p.z);
                            need.push(i);
                            prefs.push(acc);
                        }
                    }
                }
                if need.is_empty() {
                    return out;
                }
                let mut inv_acc = gf.inv(&acc).unwrap();
                for k in (0..need.len()).rev() {
                    let idx = need[k];
                    let p = points[idx].unwrap();
                    let zi = if k > 0 { gf.mul(&inv_acc, &prefs[k - 1]) } else { inv_acc };
                    inv_acc = gf.mul(&inv_acc, &p.z);
                    out[idx] = Some(AffinePt {
                        x: gf.mul(&p.x, &zi),
                        y: gf.mul(&p.y, &gf.sqr(&zi)),
                    });
                }
            }
        }
        out
    }

    fn build_comb3(&self) -> Vec<[Option<AffinePt>; 64]> {
        let steps = (self.n.bit_len() + 2) / 3;
        let z_one = self.one_z();
        let mut pow2_proj = Vec::with_capacity(6 * steps);
        let mut gk = Some(ProjPt { x: self.g_internal.x, y: self.g_internal.y, z: z_one });
        let mut qk = Some(ProjPt { x: self.q_internal.x, y: self.q_internal.y, z: z_one });
        for _ in 0..steps {
            let g2 = self.proj_double(gk);
            let g4 = self.proj_double(g2);
            let q2 = self.proj_double(qk);
            let q4 = self.proj_double(q2);
            pow2_proj.extend_from_slice(&[gk, g2, g4, qk, q2, q4]);
            gk = self.proj_double(g4);
            qk = self.proj_double(q4);
        }
        let pow2_aff = self.batch_to_internal_affine(&pow2_proj);

        let add_opt = |base: Option<ProjPt>, rhs: Option<AffinePt>| -> Option<ProjPt> {
            match rhs {
                Some(r) => self.proj_add_affine(base, r),
                None => base,
            }
        };
        let to_p1 = |a: Option<AffinePt>| -> Option<ProjPt> {
            a.map(|pt| ProjPt { x: pt.x, y: pt.y, z: z_one })
        };

        let mut odd_proj = Vec::with_capacity(8 * steps);
        for k in 0..steps {
            let s = &pow2_aff[6 * k..6 * k + 6];
            let (g1, g2, g4, q1, q2, q4) = (s[0], s[1], s[2], s[3], s[4], s[5]);
            let g6 = add_opt(to_p1(g4), g2);
            let q6 = add_opt(to_p1(q4), q2);
            odd_proj.extend_from_slice(&[
                add_opt(to_p1(g2), g1),
                add_opt(to_p1(g4), g1),
                g6,
                add_opt(g6, g1),
                add_opt(to_p1(q2), q1),
                add_opt(to_p1(q4), q1),
                q6,
                add_opt(q6, q1),
            ]);
        }
        let odd_aff = self.batch_to_internal_affine(&odd_proj);

        let mut cross_proj = Vec::with_capacity(49 * steps);
        let mut gs_rows = Vec::with_capacity(steps);
        let mut qs_rows = Vec::with_capacity(steps);
        for k in 0..steps {
            let s = &pow2_aff[6 * k..6 * k + 6];
            let o = &odd_aff[8 * k..8 * k + 8];
            let gs = [None, s[0], s[1], o[0], s[2], o[1], o[2], o[3]];
            let qs = [None, s[3], s[4], o[4], s[5], o[5], o[6], o[7]];
            gs_rows.push(gs);
            qs_rows.push(qs);
            for j in 1..8 {
                let qp = to_p1(qs[j]);
                for i in 1..8 {
                    cross_proj.push(add_opt(qp, gs[i]));
                }
            }
        }
        let cross_aff = self.batch_to_internal_affine(&cross_proj);

        let mut rows = Vec::with_capacity(steps);
        let mut cursor = 0usize;
        for k in 0..steps {
            let gs = gs_rows[k];
            let qs = qs_rows[k];
            let mut row = [None; 64];
            row[1..8].copy_from_slice(&gs[1..8]);
            for j in 1..8 {
                row[j << 3] = qs[j];
                let base = j << 3;
                for i in 1..8 {
                    row[base | i] = cross_aff[cursor];
                    cursor += 1;
                }
            }
            rows.push(row);
        }
        rows
    }

    #[inline]
    pub fn mul2_proj(&self, mut a: U512, mut b: U512) -> Option<ProjPt> {
        if a >= self.n {
            a = a.rem_general(&self.n);
        }
        if b >= self.n {
            b = b.rem_general(&self.n);
        }
        let mut acc: Option<ProjPt> = None;
        let max_bits = a.bit_len().max(b.bit_len());
        let steps = (max_bits + 2) / 3;
        for k in 0..steps {
            let idx = ((a.0[0] & 7) | ((b.0[0] & 7) << 3)) as usize;
            if idx != 0 {
                if let Some(pt) = self.comb3[k][idx] {
                    acc = self.proj_add_affine(acc, pt);
                }
            }
            a.shr_small(3);
            b.shr_small(3);
        }
        acc
    }

    #[inline]
    pub fn mul2_raw(&self, a: U512, b: U512) -> Option<AffinePt> {
        let internal = self.proj_to_internal_affine(self.mul2_proj(a, b))?;
        Some(self.from_internal_pt(&internal))
    }

    #[inline]
    pub fn mul2_equals_raw(&self, a: U512, b: U512, target_raw: &AffinePt) -> bool {
        let Some(proj) = self.mul2_proj(a, b) else {
            return false;
        };
        let target = self.to_internal_pt(target_raw);
        match &self.field {
            FieldImpl::Prime { fp, .. } => {
                if proj.z == fp.r_one {
                    return proj.x == target.x && proj.y == target.y;
                }
                let z2 = fp.sqr(&proj.z);
                let z3 = fp.mul(&z2, &proj.z);
                fp.mul(&target.x, &z2) == proj.x && fp.mul(&target.y, &z3) == proj.y
            }
            FieldImpl::Binary { gf, .. } => {
                if proj.z == U512::ONE {
                    return proj.x == target.x && proj.y == target.y;
                }
                gf.mul(&target.x, &proj.z) == proj.x && gf.mul(&target.y, &gf.sqr(&proj.z)) == proj.y
            }
        }
    }

    pub fn mul_raw(&self, scalar: U512, pt_raw: Option<AffinePt>) -> Option<AffinePt> {
        let pt_raw = pt_raw?;
        let bits = scalar.bit_len();
        if bits == 0 {
            return None;
        }
        let pt = self.to_internal_pt(&pt_raw);
        if scalar < self.n {
            if pt == self.g_internal {
                return self.mul2_raw(scalar, U512::ZERO);
            }
            if pt == self.q_internal {
                return self.mul2_raw(U512::ZERO, scalar);
            }
        }
        let mut acc = Some(ProjPt { x: pt.x, y: pt.y, z: self.one_z() });
        for bit in (0..bits - 1).rev() {
            acc = self.proj_double(acc);
            if scalar.bit(bit) {
                acc = self.proj_add_affine(acc, pt);
            }
        }
        let internal = self.proj_to_internal_affine(acc)?;
        Some(self.from_internal_pt(&internal))
    }

    #[inline]
    pub fn neg_y_raw(&self, x_raw: &U512, y_raw: &U512) -> U512 {
        match &self.field {
            FieldImpl::Prime { fp, .. } => y_raw.neg_mod(&fp.p),
            FieldImpl::Binary { .. } => x_raw.xor(y_raw),
        }
    }

    #[inline]
    pub fn canonical_sign_v4(&self, x_raw: &U512, y_raw: &U512) -> bool {
        match &self.field {
            FieldImpl::Prime { fp, .. } => *y_raw <= fp.half_p_minus_1,
            FieldImpl::Binary { .. } => x_raw.xor(y_raw) >= *y_raw,
        }
    }

    #[inline]
    pub fn add_affine_raw(&self, p_opt: Option<AffinePt>, q_opt: Option<AffinePt>) -> Option<AffinePt> {
        let Some(p) = p_opt else { return q_opt; };
        let Some(q) = q_opt else { return Some(p); };
        let pi = self.to_internal_pt(&p);
        let qi = self.to_internal_pt(&q);
        let proj = self.proj_add_affine(
            Some(ProjPt { x: pi.x, y: pi.y, z: self.one_z() }),
            qi,
        );
        let res = self.proj_to_internal_affine(proj)?;
        Some(self.from_internal_pt(&res))
    }
}

// ============================================================================
// Global Curve Registry for FFI Handles
// ============================================================================

fn registry() -> &'static RwLock<Vec<Arc<CurveCtx>>> {
    static REG: OnceLock<RwLock<Vec<Arc<CurveCtx>>>> = OnceLock::new();
    REG.get_or_init(|| RwLock::new(Vec::with_capacity(32)))
}

fn get_curve(handle: i32) -> Option<Arc<CurveCtx>> {
    if handle < 0 {
        return None;
    }
    let guard = registry().read().ok()?;
    guard.get(handle as usize).cloned()
}

// ============================================================================
// Protocol 2 Record & Batch Verification Core
// ============================================================================

#[inline]
fn dp_trailing_zero_sha256(coord_be: &[u8], dp_bits: u32) -> bool {
    let d = sha256(coord_be);
    let tail = u64::from_be_bytes([0, 0, 0, d[27], d[28], d[29], d[30], d[31]]);
    let mask = if dp_bits >= 64 { u64::MAX } else { (1u64 << dp_bits) - 1 };
    (tail & mask) == 0
}

#[inline]
fn decode_and_check_one(
    ctx: &CurveCtx,
    walk_version: u32,
    dp_bits: u32,
    dp_shift: u32,
    fb: usize,
    sb: usize,
    rec: &[u8],
) -> Result<(u64, AffinePt, U512, U512), i32> {
    let trail_id = u64::from_le_bytes(rec[0..8].try_into().unwrap());
    let steps = u64::from_le_bytes(rec[8..16].try_into().unwrap());
    if steps == 0 || steps > MAX_TRAIL_STEPS {
        return Err(ERR_TRAIL_STEPS);
    }
    let c0 = 16;
    let c1 = c0 + fb;
    let c2 = c1 + fb;
    let c3 = c2 + sb;
    let c4 = c3 + sb;

    let x = U512::from_be_bytes(&rec[c0..c1]).ok_or(ERR_COORD_RANGE)?;
    let y = U512::from_be_bytes(&rec[c1..c2]).ok_or(ERR_COORD_RANGE)?;
    if x >= ctx.coord_limit || y >= ctx.coord_limit {
        return Err(ERR_COORD_RANGE);
    }
    let a = U512::from_be_bytes(&rec[c2..c3]).ok_or(ERR_SCALAR_RANGE)?;
    let b = U512::from_be_bytes(&rec[c3..c4]).ok_or(ERR_SCALAR_RANGE)?;
    if a >= ctx.n || b >= ctx.n {
        return Err(ERR_SCALAR_RANGE);
    }
    let pt = AffinePt { x, y };

    match walk_version {
        2 => {
            if !dp_trailing_zero_sha256(&rec[c0..c2], dp_bits) {
                return Err(ERR_DP_PREDICATE);
            }
        }
        3 => {
            if x.low_window(dp_shift as usize, dp_bits as usize) != 0 {
                return Err(ERR_DP_PREDICATE);
            }
        }
        4 => {
            if x.low_window(dp_shift as usize, dp_bits as usize) != 0 {
                return Err(ERR_DP_PREDICATE);
            }
            if !ctx.canonical_sign_v4(&x, &y) {
                return Err(ERR_V4_SIGN);
            }
        }
        5 => {
            // In walk 5, check_record -> distinguished -> selector -> canonical_point -> instance.neg,
            // which requires on_curve first.
            if !ctx.on_curve_raw(&pt) {
                return Err(ERR_V5_OFF_CURVE);
            }
            let neg_y = ctx.neg_y_raw(&x, &y);
            let negated = neg_y < y;
            if negated {
                let mut rep_bytes = [0u8; 128];
                rep_bytes[..fb].copy_from_slice(&rec[c0..c1]);
                neg_y.to_be_bytes(fb, &mut rep_bytes[fb..2 * fb]);
                if !dp_trailing_zero_sha256(&rep_bytes[..2 * fb], dp_bits) {
                    return Err(ERR_DP_PREDICATE);
                }
                return Err(ERR_V5_REP);
            }
            if !dp_trailing_zero_sha256(&rec[c0..c2], dp_bits) {
                return Err(ERR_DP_PREDICATE);
            }
        }
        _ => return Err(-2),
    }
    Ok((trail_id, pt, a, b))
}

fn check_trail_b(
    ctx: &CurveCtx,
    walk_version: u32,
    ns_id_32: &[u8; 32],
    run_uuid_16: &[u8; 16],
    trail_id: u64,
    b_val: &U512,
) -> Result<(), i32> {
    let negation = walk_version == 4 || walk_version == 5;
    // Domain: b"ecc-start-v2:" (13) || ns_id_32 (32) || run_uuid_16 (16) || trail_id_le (8) || [counter] (1) || [tag] (1) = 71 bytes
    let mut seed = [0u8; 71];
    seed[0..13].copy_from_slice(b"ecc-start-v2:");
    seed[13..45].copy_from_slice(ns_id_32);
    seed[45..61].copy_from_slice(run_uuid_16);
    seed[61..69].copy_from_slice(&trail_id.to_le_bytes());
    seed[69] = 0;
    seed[70] = b'b';

    let b0 = derive_scalar(&seed, &ctx.n, true).ok_or(ERR_TRAIL_EXHAUSTED)?;
    if *b_val == b0 || (negation && *b_val == b0.neg_mod(&ctx.n)) {
        return Ok(());
    }

    // Counter 0 hits infinity with probability ~1/n; derive full start across counters 0..256.
    for counter in 0u16..256u16 {
        seed[69] = counter as u8;
        seed[70] = b'a';
        let a_c = derive_scalar(&seed, &ctx.n, false).ok_or(ERR_TRAIL_EXHAUSTED)?;
        seed[70] = b'b';
        let mut b_c = derive_scalar(&seed, &ctx.n, true).ok_or(ERR_TRAIL_EXHAUSTED)?;
        if let Some(pt) = ctx.mul2_raw(a_c, b_c) {
            if walk_version == 5 {
                let neg_y = ctx.neg_y_raw(&pt.x, &pt.y);
                if neg_y < pt.y {
                    b_c = b_c.neg_mod(&ctx.n);
                }
            }
            if *b_val == b_c || (negation && *b_val == b_c.neg_mod(&ctx.n)) {
                return Ok(());
            }
            return Err(ERR_TRAIL_B);
        }
    }
    Err(ERR_TRAIL_EXHAUSTED)
}

// ============================================================================
// C-ABI Exports for ctypes
// ============================================================================

unsafe fn read_u512_ptr(ptr: *const u8, len: usize) -> Option<U512> {
    if len > 0 && ptr.is_null() {
        return None;
    }
    let bytes = if len == 0 { &[] } else { slice::from_raw_parts(ptr, len) };
    U512::from_be_bytes(bytes)
}

#[no_mangle]
pub unsafe extern "C" fn ecc_register_curve(
    field_kind: u8,
    bits: u32,
    modulus_be: *const u8,
    mod_len: usize,
    a_be: *const u8,
    a_len: usize,
    b_be: *const u8,
    b_len: usize,
    n_be: *const u8,
    n_len: usize,
    gx_be: *const u8,
    gx_len: usize,
    gy_be: *const u8,
    gy_len: usize,
    qx_be: *const u8,
    qx_len: usize,
    qy_be: *const u8,
    qy_len: usize,
) -> i32 {
    let Some(modulus) = read_u512_ptr(modulus_be, mod_len) else { return -1; };
    let Some(a) = read_u512_ptr(a_be, a_len) else { return -1; };
    let Some(b) = read_u512_ptr(b_be, b_len) else { return -1; };
    let Some(n) = read_u512_ptr(n_be, n_len) else { return -1; };
    let Some(gx) = read_u512_ptr(gx_be, gx_len) else { return -1; };
    let Some(gy) = read_u512_ptr(gy_be, gy_len) else { return -1; };
    let Some(qx) = read_u512_ptr(qx_be, qx_len) else { return -1; };
    let Some(qy) = read_u512_ptr(qy_be, qy_len) else { return -1; };

    let is_binary = match field_kind {
        0 => false,
        1 => true,
        _ => return -1,
    };
    let Some(ctx) = CurveCtx::new(
        is_binary,
        bits as usize,
        modulus,
        a,
        b,
        n,
        AffinePt { x: gx, y: gy },
        AffinePt { x: qx, y: qy },
    ) else {
        return -1;
    };
    let Ok(mut guard) = registry().write() else {
        return -1;
    };
    let id = guard.len();
    if id > i32::MAX as usize {
        return -1;
    }
    guard.push(Arc::new(ctx));
    id as i32
}

#[no_mangle]
pub unsafe extern "C" fn ecc_curve_mul2(
    handle: i32,
    a_be: *const u8,
    a_len: usize,
    b_be: *const u8,
    b_len: usize,
    field_bytes: usize,
    out_xy: *mut u8,
) -> i32 {
    if out_xy.is_null() || field_bytes == 0 || field_bytes > 64 {
        return -1;
    }
    let Some(ctx) = get_curve(handle) else { return -1; };
    let Some(a) = read_u512_ptr(a_be, a_len) else { return -1; };
    let Some(b) = read_u512_ptr(b_be, b_len) else { return -1; };
    match ctx.mul2_raw(a, b) {
        None => 0,
        Some(pt) => {
            let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
            pt.x.to_be_bytes(field_bytes, &mut out[..field_bytes]);
            pt.y.to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
            1
        }
    }
}

#[no_mangle]
pub unsafe extern "C" fn ecc_curve_mul2_equals(
    handle: i32,
    a_be: *const u8,
    a_len: usize,
    b_be: *const u8,
    b_len: usize,
    tx_be: *const u8,
    tx_len: usize,
    ty_be: *const u8,
    ty_len: usize,
) -> i32 {
    let Some(ctx) = get_curve(handle) else { return -1; };
    let Some(a) = read_u512_ptr(a_be, a_len) else { return -1; };
    let Some(b) = read_u512_ptr(b_be, b_len) else { return -1; };
    let Some(tx) = read_u512_ptr(tx_be, tx_len) else { return -1; };
    let Some(ty) = read_u512_ptr(ty_be, ty_len) else { return -1; };
    if ctx.mul2_equals_raw(a, b, &AffinePt { x: tx, y: ty }) {
        1
    } else {
        0
    }
}

#[no_mangle]
pub unsafe extern "C" fn ecc_curve_mul(
    handle: i32,
    k_be: *const u8,
    k_len: usize,
    px_be: *const u8,
    px_len: usize,
    py_be: *const u8,
    py_len: usize,
    field_bytes: usize,
    out_xy: *mut u8,
) -> i32 {
    if out_xy.is_null() || field_bytes == 0 || field_bytes > 64 {
        return -1;
    }
    let Some(ctx) = get_curve(handle) else { return -1; };
    let Some(k) = read_u512_ptr(k_be, k_len) else { return -1; };
    let Some(px) = read_u512_ptr(px_be, px_len) else { return -1; };
    let Some(py) = read_u512_ptr(py_be, py_len) else { return -1; };
    match ctx.mul_raw(k, Some(AffinePt { x: px, y: py })) {
        None => 0,
        Some(pt) => {
            let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
            pt.x.to_be_bytes(field_bytes, &mut out[..field_bytes]);
            pt.y.to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
            1
        }
    }
}

/// Phase 1 only: validates codec canonicality + DP predicate + walk class representative
/// across every record in `raw` (exact match to `Namespace.decode` checks).
#[no_mangle]
pub unsafe extern "C" fn ecc_decode_check_v2_batch(
    handle: i32,
    walk_version: u32,
    dp_bits: u32,
    dp_shift: u32,
    field_bytes: u32,
    scalar_bytes: u32,
    raw: *const u8,
    raw_len: usize,
    out_fail_index: *mut usize,
) -> i32 {
    if raw.is_null() || raw_len == 0 {
        return -1;
    }
    let Some(ctx) = get_curve(handle) else { return -1; };
    let fb = field_bytes as usize;
    let sb = scalar_bytes as usize;
    let rb = 16 + 2 * fb + 2 * sb;
    if rb == 16 || fb > 64 || sb > 64 || raw_len % rb != 0 {
        return -1;
    }
    let data = slice::from_raw_parts(raw, raw_len);
    let count = raw_len / rb;
    for i in 0..count {
        let rec = &data[i * rb..(i + 1) * rb];
        if let Err(code) = decode_and_check_one(&ctx, walk_version, dp_bits, dp_shift, fb, sb, rec) {
            if !out_fail_index.is_null() {
                *out_fail_index = i;
            }
            return code;
        }
    }
    0
}

/// Full Protocol 2 batch verification across `[start_index .. end_index)` assuming
/// `raw` has already passed `decode_check` (or running decode_check when `run_decode != 0`),
/// seeding `checked_witnesses` from `[0 .. start_index)`.
#[no_mangle]
pub unsafe extern "C" fn ecc_verify_v2_batch_range(
    handle: i32,
    walk_version: u32,
    dp_bits: u32,
    dp_shift: u32,
    field_bytes: u32,
    scalar_bytes: u32,
    ns_id_32: *const u8,
    run_uuid_16: *const u8,
    check_trails: u8,
    raw: *const u8,
    raw_len: usize,
    start_index: usize,
    end_index: usize,
    out_fail_index: *mut usize,
) -> i32 {
    if raw.is_null() || raw_len == 0 {
        return -1;
    }
    if check_trails != 0 && (ns_id_32.is_null() || run_uuid_16.is_null()) {
        return -1;
    }
    let Some(ctx) = get_curve(handle) else { return -1; };
    let fb = field_bytes as usize;
    let sb = scalar_bytes as usize;
    let rb = 16 + 2 * fb + 2 * sb;
    if rb == 16 || fb > 64 || sb > 64 || raw_len % rb != 0 {
        return -1;
    }
    let count = raw_len / rb;
    if start_index > end_index || end_index > count {
        return -1;
    }
    let data = slice::from_raw_parts(raw, raw_len);
    let ns_arr: [u8; 32] = if check_trails != 0 {
        slice::from_raw_parts(ns_id_32, 32).try_into().unwrap()
    } else {
        [0u8; 32]
    };
    let run_arr: [u8; 16] = if check_trails != 0 {
        slice::from_raw_parts(run_uuid_16, 16).try_into().unwrap()
    } else {
        [0u8; 16]
    };

    let mut checked_witnesses: HashSet<&[u8]> = HashSet::with_capacity(end_index);
    for i in 0..start_index {
        checked_witnesses.insert(&data[i * rb + 16..(i + 1) * rb]);
    }
    let mut checked_trails: HashSet<(u64, U512)> = HashSet::with_capacity(end_index - start_index);

    for i in start_index..end_index {
        let rec = &data[i * rb..(i + 1) * rb];
        let (trail_id, pt, a, b) =
            match decode_and_check_one(&ctx, walk_version, dp_bits, dp_shift, fb, sb, rec) {
                Ok(v) => v,
                Err(code) => {
                    if !out_fail_index.is_null() {
                        *out_fail_index = i;
                    }
                    return code;
                }
            };
        let pw = &rec[16..rb];
        if !checked_witnesses.contains(pw) {
            if !ctx.on_curve_raw(&pt) {
                if !out_fail_index.is_null() {
                    *out_fail_index = i;
                }
                return ERR_NOT_ON_CURVE;
            }
            if !ctx.mul2_equals_raw(a, b, &pt) {
                if !out_fail_index.is_null() {
                    *out_fail_index = i;
                }
                return ERR_NOT_AG_BQ;
            }
            checked_witnesses.insert(pw);
        }
        if check_trails != 0 && !checked_trails.contains(&(trail_id, b)) {
            if let Err(code) = check_trail_b(&ctx, walk_version, &ns_arr, &run_arr, trail_id, &b) {
                if !out_fail_index.is_null() {
                    *out_fail_index = i;
                }
                return code;
            }
            checked_trails.insert((trail_id, b));
        }
    }
    0
}

/// Compact point-index batch entry extractor (`pointindex.Merger._entries`):
/// deduplicates `(point_key || witness)` slices across `raw`, writes 16-byte
/// `sha256(point_key)[0..8] || ((seq << 24) | idx).to_be_bytes()` into `out_entries`,
/// and writes 12-bit part IDs (`0..4095`) into `out_parts`.
#[no_mangle]
pub unsafe extern "C" fn ecc_pointindex_entries(
    raw: *const u8,
    raw_len: usize,
    record_bytes: usize,
    field_bytes: usize,
    seq: u64,
    out_entries: *mut u8,
    out_parts: *mut u16,
) -> isize {
    const MAX_SEQ: u64 = (1u64 << 40) - 1;
    const MAX_RECORD_INDEX: usize = (1usize << 24) - 1;
    if raw.is_null() || out_entries.is_null() || out_parts.is_null() {
        return -1;
    }
    if seq == 0 || seq > MAX_SEQ || record_bytes <= 16 + 2 * field_bytes || raw_len % record_bytes != 0 {
        return -1;
    }
    let count = raw_len / record_bytes;
    if count > MAX_RECORD_INDEX + 1 {
        return -1;
    }
    let data = slice::from_raw_parts(raw, raw_len);
    let entries_buf = slice::from_raw_parts_mut(out_entries, count * 16);
    let parts_buf = slice::from_raw_parts_mut(out_parts, count);

    let point_end = 16 + 2 * field_bytes;
    let seq_shifted = seq << 24;
    let mut seen: HashSet<&[u8]> = HashSet::with_capacity(count);
    let mut unique = 0usize;

    for idx in 0..count {
        let rec = &data[idx * record_bytes..(idx + 1) * record_bytes];
        let pw = &rec[16..record_bytes];
        if !seen.insert(pw) {
            continue;
        }
        let digest = sha256(&rec[16..point_end]);
        let loc = (seq_shifted | (idx as u64)).to_be_bytes();
        let dst = &mut entries_buf[unique * 16..(unique + 1) * 16];
        dst[0..8].copy_from_slice(&digest[0..8]);
        dst[8..16].copy_from_slice(&loc);
        parts_buf[unique] = ((digest[0] as u16) << 4) | ((digest[1] as u16) >> 4);
        unique += 1;
    }
    unique as isize
}

#[inline]
fn inv_mod_u64(a: u64, p: u64) -> Option<u64> {
    if a == 0 {
        return None;
    }
    let mut t: i128 = 0;
    let mut new_t: i128 = 1;
    let mut r: i128 = p as i128;
    let mut new_r: i128 = a as i128;
    while new_r != 0 {
        let q = r / new_r;
        let next_t = t - q * new_t;
        t = new_t;
        new_t = next_t;
        let next_r = r - q * new_r;
        r = new_r;
        new_r = next_r;
    }
    if r != 1 {
        return None;
    }
    if t < 0 {
        t += p as i128;
    }
    Some(t as u64)
}

/// Native Rust replay of `eccpool` Pollard-rho segments (`eccpool.walk.replay_segment`).
///
/// Return codes:
/// - `0`: segment finished cleanly; final `(x, y)` written to `out_xy` (`2 * field_bytes` BE).
/// - `1`: walk hit point at infinity.
/// - `2`: distinguished point reached early at step `*out_early_step`; early `(x, y)` written to `out_xy`.
/// - `3`: `expect_dp_at_end != 0` and final point is not distinguished; final `(x, y)` written to `out_xy`.
/// - `< 0`: invalid parameters.
#[allow(clippy::too_many_arguments, clippy::missing_safety_doc)]
#[no_mangle]
pub unsafe extern "C" fn ecc_pool_replay_segment(
    handle: i32,
    dp_bits: u32,
    r: u32,
    mults_xy: *const u8,
    field_bytes: usize,
    px_be: *const u8,
    py_be: *const u8,
    steps: usize,
    expect_dp_at_end: u8,
    out_xy: *mut u8,
    out_early_step: *mut usize,
) -> i32 {
    if mults_xy.is_null() || px_be.is_null() || py_be.is_null() || out_xy.is_null() {
        return -1;
    }
    if field_bytes == 0 || field_bytes > 64 || r < 2 || (r & (r - 1)) != 0 || dp_bits == 0 || dp_bits > 60 {
        return -1;
    }
    let Some(ctx) = get_curve(handle) else { return -1; };
    let r_usize = r as usize;
    let mults_slice = slice::from_raw_parts(mults_xy, r_usize * 2 * field_bytes);
    let mut mults = Vec::with_capacity(r_usize);
    for j in 0..r_usize {
        let base = j * 2 * field_bytes;
        let Some(mx) = U512::from_be_bytes(&mults_slice[base..base + field_bytes]) else { return -1; };
        let Some(my) = U512::from_be_bytes(&mults_slice[base + field_bytes..base + 2 * field_bytes]) else { return -1; };
        mults.push(AffinePt { x: mx, y: my });
    }
    let Some(px) = U512::from_be_bytes(slice::from_raw_parts(px_be, field_bytes)) else { return -1; };
    let Some(py) = U512::from_be_bytes(slice::from_raw_parts(py_be, field_bytes)) else { return -1; };

    let dp_mask = (1u64 << dp_bits) - 1;
    let r_mask = (r as u64) - 1;
    let mut cur = AffinePt { x: px, y: py };

    // Ultra-fast u64/u128 path for <= 64-bit prime curves (ecc32..ecc64 / gl32..gl64 / pool tests)
    if let FieldImpl::Prime { ref fp, ref a_m, .. } = ctx.field {
        if fp.limbs == 1 {
            let p64 = fp.p.0[0];
            let p128 = p64 as u128;
            let a64 = fp.from_mont(a_m).0[0] as u128;
            let mults64: Vec<(u64, u64)> = mults.iter().map(|pt| (pt.x.0[0], pt.y.0[0])).collect();
            let mut cx = cur.x.0[0];
            let mut cy = cur.y.0[0];
            for i in 1..=steps {
                let idx = ((cx >> dp_bits) & r_mask) as usize;
                let (rx, ry) = mults64[idx];
                let lam = if cx == rx {
                    if (cy as u128 + ry as u128) % p128 == 0 {
                        return 1;
                    }
                    let two_y = ((2 * (cy as u128)) % p128) as u64;
                    let Some(inv) = inv_mod_u64(two_y, p64) else { return 1; };
                    let cx128 = cx as u128;
                    let num = (3 * ((cx128 * cx128) % p128) + a64) % p128;
                    ((num * (inv as u128)) % p128) as u64
                } else {
                    let dx = if rx >= cx { rx - cx } else { p64 - (cx - rx) };
                    let dy = if ry >= cy { ry - cy } else { p64 - (cy - ry) };
                    let Some(inv) = inv_mod_u64(dx, p64) else { return 1; };
                    (((dy as u128) * (inv as u128)) % p128) as u64
                };
                let lam2 = ((lam as u128 * lam as u128) % p128) as u64;
                let t1 = if lam2 >= cx { lam2 - cx } else { p64 - (cx - lam2) };
                let x3 = if t1 >= rx { t1 - rx } else { p64 - (rx - t1) };
                let dx13 = if cx >= x3 { cx - x3 } else { p64 - (x3 - cx) };
                let prod = ((lam as u128 * dx13 as u128) % p128) as u64;
                let y3 = if prod >= cy { prod - cy } else { p64 - (cy - prod) };
                cx = x3;
                cy = y3;
                if (cx & dp_mask) == 0 && i < steps {
                    let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
                    U512([cx, 0, 0, 0, 0, 0, 0, 0]).to_be_bytes(field_bytes, &mut out[..field_bytes]);
                    U512([cy, 0, 0, 0, 0, 0, 0, 0]).to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
                    if !out_early_step.is_null() {
                        *out_early_step = i;
                    }
                    return 2;
                }
            }
            let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
            U512([cx, 0, 0, 0, 0, 0, 0, 0]).to_be_bytes(field_bytes, &mut out[..field_bytes]);
            U512([cy, 0, 0, 0, 0, 0, 0, 0]).to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
            if expect_dp_at_end != 0 && (cx & dp_mask) != 0 {
                return 3;
            }
            return 0;
        }
        let mults_m: Vec<AffinePt> = mults.iter().map(|pt| ctx.to_internal_pt(pt)).collect();
        let mut cur_m = ctx.to_internal_pt(&cur);
        for i in 1..=steps {
            let idx = (cur.x.low_window(dp_bits as usize, 16) & r_mask) as usize;
            let rhs = mults_m[idx];
            // Affine addition in Montgomery domain
            let next_m = if cur_m.x == rhs.x {
                if fp.add(&cur_m.y, &rhs.y).is_zero() {
                    return 1;
                }
                let two_y = fp.dbl(&cur_m.y);
                let Some(inv) = fp.inv_mont(&two_y) else { return 1; };
                let x2 = fp.sqr(&cur_m.x);
                let num = fp.add(&fp.add(&fp.dbl(&x2), &x2), a_m);
                let lam = fp.mul(&num, &inv);
                let x3 = fp.sub(&fp.sqr(&lam), &fp.dbl(&cur_m.x));
                let y3 = fp.sub(&fp.mul(&lam, &fp.sub(&cur_m.x, &x3)), &cur_m.y);
                AffinePt { x: x3, y: y3 }
            } else {
                let dx = fp.sub(&rhs.x, &cur_m.x);
                let Some(inv) = fp.inv_mont(&dx) else { return 1; };
                let lam = fp.mul(&fp.sub(&rhs.y, &cur_m.y), &inv);
                let x3 = fp.sub(&fp.sub(&fp.sqr(&lam), &cur_m.x), &rhs.x);
                let y3 = fp.sub(&fp.mul(&lam, &fp.sub(&cur_m.x, &x3)), &cur_m.y);
                AffinePt { x: x3, y: y3 }
            };
            cur_m = next_m;
            cur.x = fp.from_mont(&cur_m.x);
            if (cur.x.0[0] & dp_mask) == 0 && i < steps {
                cur.y = fp.from_mont(&cur_m.y);
                let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
                cur.x.to_be_bytes(field_bytes, &mut out[..field_bytes]);
                cur.y.to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
                if !out_early_step.is_null() {
                    *out_early_step = i;
                }
                return 2;
            }
        }
        cur.y = fp.from_mont(&cur_m.y);
        let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
        cur.x.to_be_bytes(field_bytes, &mut out[..field_bytes]);
        cur.y.to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
        if expect_dp_at_end != 0 && (cur.x.0[0] & dp_mask) != 0 {
            return 3;
        }
        return 0;
    }

    for i in 1..=steps {
        let idx = (cur.x.low_window(dp_bits as usize, 16) & r_mask) as usize;
        let Some(next) = ctx.add_affine_raw(Some(cur), Some(mults[idx])) else {
            return 1;
        };
        cur = next;
        if (cur.x.0[0] & dp_mask) == 0 && i < steps {
            let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
            cur.x.to_be_bytes(field_bytes, &mut out[..field_bytes]);
            cur.y.to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
            if !out_early_step.is_null() {
                *out_early_step = i;
            }
            return 2;
        }
    }
    let out = slice::from_raw_parts_mut(out_xy, 2 * field_bytes);
    cur.x.to_be_bytes(field_bytes, &mut out[..field_bytes]);
    cur.y.to_be_bytes(field_bytes, &mut out[field_bytes..2 * field_bytes]);
    if expect_dp_at_end != 0 && (cur.x.0[0] & dp_mask) != 0 {
        return 3;
    }
    0
}

// ============================================================================
// Unit Tests (`cargo test`)
// ============================================================================

#[cfg(test)]
mod tests {
    use super::*;

    fn hex_to_bytes(s: &str) -> Vec<u8> {
        let s = s.strip_prefix("0x").unwrap_or(s);
        let padded = if s.len() % 2 == 1 { format!("0{s}") } else { s.to_string() };
        (0..padded.len())
            .step_by(2)
            .map(|i| u8::from_str_radix(&padded[i..i + 2], 16).unwrap())
            .collect()
    }

    fn u512_hex(s: &str) -> U512 {
        U512::from_be_bytes(&hex_to_bytes(s)).unwrap()
    }

    fn bytes_to_hex(b: &[u8]) -> String {
        b.iter().map(|x| format!("{x:02x}")).collect()
    }

    #[test]
    fn test_sha256_nist_vectors() {
        assert_eq!(
            bytes_to_hex(&sha256(b"")),
            "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
        );
        assert_eq!(
            bytes_to_hex(&sha256(b"abc")),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
        );
        assert_eq!(
            bytes_to_hex(&sha256(b"abcdbcdecdefdefgefghfghighijhijkijkljklmklmnlmnomnopnopq")),
            "248d6a61d20638b8e5c026930c3e6039a33ce45964ff2167f6ecedd419db06c1"
        );
    }

    #[test]
    fn test_shake256_nist_vectors() {
        let mut out = [0u8; 32];
        shake256(b"", &mut out);
        assert_eq!(
            bytes_to_hex(&out),
            "46b9dd2b0ba88d13233b3feb743eeb243fcd52ea62b81b82b50c27646ed5762f"
        );
        let mut long_out = [0u8; 200];
        shake256(&[0xA3; 200], &mut long_out);
        // Check deterministic multi-block absorb + multi-block squeeze
        assert_ne!(&long_out[..32], &long_out[136..168]);
    }

    #[test]
    fn test_clmul64_hardware_matches_portable() {
        let samples = [
            0u64,
            1,
            2,
            u64::MAX,
            0x9E37_79B9_7F4A_7C15,
            0xDEAD_BEEF_CAFE_BABE,
            0x8000_0000_0000_0001,
            0x5555_5555_5555_5555,
            0xAAAA_AAAA_AAAA_AAAA,
        ];
        for &a in &samples {
            for &b in &samples {
                assert_eq!(clmul64(a, b), clmul64_portable(a, b));
            }
        }
    }

    #[test]
    fn test_fp_montgomery_and_prime_curve_exceptional_branches() {
        // Exact ECCp-131 & ECCp-359 parameters from instances.json
        for (bits, p_s, a_s, b_s, n_s, gx_s, gy_s, qx_s, qy_s) in [
            (
                131usize,
                "0x48e1d43f293469e33194c43186b3abc0b",
                "0x41cb121ce2b31f608a76fc8f23d73cb66",
                "0x2f74f717e8dec90991e5ea9b2ff03da58",
                "0x48e1d43f293469e317f7ed728f6b8e6f1",
                "0x3df84a96b5688ef574fa91a32e197198a",
                "0x14721161917a44fb7b4626f36f0942e71",
                "0x3aa6f004fc62e2da1ed0bfb62c3ffb568",
                "0x9c21c284ba8a445bb2701bf55e3a67ed",
            ),
            (
                359usize,
                "0x58d8420df55d2b2000fe2a55a032ab225f544f8cb69cdf219b0e39423721f32a199d58685c903f1643908ba969",
                "0x877aebb1771a6eea1a7681809b68846818d6434edf6b4ef2381672de2cae70cb1ba3e6a5fbd6de67170e4fc62",
                "0x3ade22e91f88ec93165a5ba6f151aa1ef265ff5fd012f30b9a2d12a0e2c3f5d7e695ddb2fa75de2139e61d8dc8",
                "0x58d8420df55d2b2000fe2a55a032ab225f544f8cb69cd0be1504766b9dd626631a535ba1ba6cb8d062f94102ed",
                "0x2f912b99ad5d761593c2ce9d2454ee91efd1c698a0da7c2efe0db8696406885e63edb5cd29c2735ec12183312d",
                "0x335e0c161bab13bc46de0cd4e0ba17913b9c1ee26a3dcf9022de77431896f329d8283b3dc93c469564f9043caa",
                "0x10e3208f62a90ae4aef55eb0a71f7334432af091c5e9d5046170c9835ec1b92167698dcd0b8e9040bdc3afa0b0",
                "0x15038878664a36573c40d10b3f5fcd999ee1b619bfa84614ef172fefd4949f188e39bb40e1a767a6df7458a13d",
            ),
        ] {
            let p = u512_hex(p_s);
            let a = u512_hex(a_s);
            let b = u512_hex(b_s);
            let n = u512_hex(n_s);
            let g = AffinePt { x: u512_hex(gx_s), y: u512_hex(gy_s) };
            let q = AffinePt { x: u512_hex(qx_s), y: u512_hex(qy_s) };
            let ctx = CurveCtx::new(false, bits, p, a, b, n, g, q).expect("valid prime curve");
            assert!(ctx.on_curve_raw(&g));
            assert!(ctx.on_curve_raw(&q));
            assert_eq!(ctx.mul_raw(n, Some(g)), None);
            assert_eq!(ctx.mul_raw(n, Some(q)), None);

            // Exceptional branches: P + (-P) == O, P + P == 2P, 0*G + 0*Q == O
            let neg_g = AffinePt { x: g.x, y: ctx.neg_y_raw(&g.x, &g.y) };
            assert_eq!(ctx.add_affine_raw(Some(g), Some(neg_g)), None);
            let g2 = ctx.add_affine_raw(Some(g), Some(g)).unwrap();
            assert_eq!(ctx.mul_raw(U512([2, 0, 0, 0, 0, 0, 0, 0]), Some(g)), Some(g2));
            assert_eq!(ctx.mul2_raw(U512::ZERO, U512::ZERO), None);

            // Linear combination check: 7*G + 11*Q
            let s7 = U512([7, 0, 0, 0, 0, 0, 0, 0]);
            let s11 = U512([11, 0, 0, 0, 0, 0, 0, 0]);
            let lhs = ctx.mul2_raw(s7, s11).unwrap();
            let rhs = ctx
                .add_affine_raw(ctx.mul_raw(s7, Some(g)), ctx.mul_raw(s11, Some(q)))
                .unwrap();
            assert_eq!(lhs, rhs);
            assert!(ctx.mul2_equals_raw(s7, s11, &rhs));
            assert!(!ctx.mul2_equals_raw(s7, U512([12, 0, 0, 0, 0, 0, 0, 0]), &rhs));
        }
    }

    #[test]
    fn test_gf2m_and_binary_curve_exceptional_branches() {
        // Exact ECC2-131 & ECC2-353 parameters from instances.json
        for (bits, mod_s, a_s, b_s, n_s, gx_s, gy_s, qx_s, qy_s) in [
            (
                131usize,
                "0x800000000000000000000000000002007",
                "0x7ebcb7eecc296a1c4a1a14f2c9e44352e",
                "0x610b0a57c73649ad0093bdd622a61d81",
                "0x400000000000000026abb991fe311fe83",
                "0x439cbc8dc73aa981030d5bc57b331663",
                "0x14904c07d4f25a16c2de036d60b762bd4",
                "0x602339c5db0e9c694ac8908528c51c440",
                "0x4f7b99169fa1a0f2737813742b1588cb8",
            ),
            (
                359usize,
                "0x800000000000000000000000000000000000000000000000000000000000000000000000100000000000000001",
                "0x6962e67e43fb6d66c46c7fddf5a22e2c8857537c428fd691a26d2f9baeb871c276dfa9928f01634b1459cf431e",
                "0x2472e2d0197c49363f1fe7f5b6db075d52b6947d135d8ca445805d39bc345626089687742b6329e70680231988",
                "0x1af286bca1af286bca1af286bca1af286bca1af286bc9fb8f6b85c556892c20a7eb964fe7719e74f490758d3b",
                "0xef6a87d27d25ea944a629664a9d34664c6a79dd86360d8ab57fae11df30cb6e78c7e01ba3adc081fa76048092",
                "0x1da4ed719174e356fc0f968e80d2974965bb90805dbb1d8fe57333dfa50d163b88465bb5fb55046f949ae27f51",
                "0x4bd3c6e97bff49c1b3fd667684834fbe8d17e22f94f795480bd5166b04a267f94033d61fba43fdf62758982462",
                "0x605f4bc8221f266f724def750069b240a67ac4adac15386354d7e1700c5f5f3fb6769f26130d73a8d721a019e4",
            ),
        ] {
            let modulus = u512_hex(mod_s);
            let a = u512_hex(a_s);
            let b = u512_hex(b_s);
            let n = u512_hex(n_s);
            let g = AffinePt { x: u512_hex(gx_s), y: u512_hex(gy_s) };
            let q = AffinePt { x: u512_hex(qx_s), y: u512_hex(qy_s) };
            let ctx = CurveCtx::new(true, bits, modulus, a, b, n, g, q).expect("valid binary curve");

            assert!(ctx.on_curve_raw(&g));
            assert!(ctx.on_curve_raw(&q));
            assert_eq!(ctx.mul_raw(n, Some(g)), None);
            assert_eq!(ctx.mul_raw(n, Some(q)), None);

            // Exceptional branches: P + (-P) == O, P + P == 2P, 0*G + 0*Q == O
            let neg_g = AffinePt { x: g.x, y: ctx.neg_y_raw(&g.x, &g.y) };
            assert_eq!(ctx.add_affine_raw(Some(g), Some(neg_g)), None);
            let g2 = ctx.add_affine_raw(Some(g), Some(g)).unwrap();
            assert_eq!(ctx.mul_raw(U512([2, 0, 0, 0, 0, 0, 0, 0]), Some(g)), Some(g2));
            assert_eq!(ctx.mul2_raw(U512::ZERO, U512::ZERO), None);

            // GF(2^m) inverse check
            if let FieldImpl::Binary { ref gf, .. } = ctx.field {
                let inv = gf.inv(&g.x).unwrap();
                assert_eq!(gf.mul(&g.x, &inv), U512::ONE);
            }

            // Linear combination: 23*G + 41*Q
            let s23 = U512([23, 0, 0, 0, 0, 0, 0, 0]);
            let s41 = U512([41, 0, 0, 0, 0, 0, 0, 0]);
            let lhs = ctx.mul2_raw(s23, s41).unwrap();
            let rhs = ctx
                .add_affine_raw(ctx.mul_raw(s23, Some(g)), ctx.mul_raw(s41, Some(q)))
                .unwrap();
            assert_eq!(lhs, rhs);
            assert!(ctx.mul2_equals_raw(s23, s41, &rhs));
            assert!(!ctx.mul2_equals_raw(U512([24, 0, 0, 0, 0, 0, 0, 0]), s41, &rhs));
        }
    }

    #[test]
    fn test_pointindex_entries_deduplicates_and_formats_locators() {
        // 3 records of 24 bytes each (16B prefix + 4B point_key + 4B witness), record 2 duplicates record 0's point+witness
        let mut raw = Vec::new();
        // Record 0: point = [1,2,3,4], witness = [9,9,9,9]
        raw.extend_from_slice(&0u64.to_le_bytes());
        raw.extend_from_slice(&1u64.to_le_bytes());
        raw.extend_from_slice(&[1, 2, 3, 4, 9, 9, 9, 9]);
        // Record 1: point = [5,6,7,8], witness = [8,8,8,8]
        raw.extend_from_slice(&1u64.to_le_bytes());
        raw.extend_from_slice(&2u64.to_le_bytes());
        raw.extend_from_slice(&[5, 6, 7, 8, 8, 8, 8, 8]);
        // Record 2: different trail prefix, identical point+witness to Record 0
        raw.extend_from_slice(&99u64.to_le_bytes());
        raw.extend_from_slice(&5u64.to_le_bytes());
        raw.extend_from_slice(&[1, 2, 3, 4, 9, 9, 9, 9]);

        let mut entries = [0u8; 48];
        let mut parts = [0u16; 3];
        let n = unsafe {
            ecc_pointindex_entries(raw.as_ptr(), raw.len(), 24, 2, 5, entries.as_mut_ptr(), parts.as_mut_ptr())
        };
        assert_eq!(n, 2);
        let fp0 = &sha256(&[1, 2, 3, 4])[0..8];
        let fp1 = &sha256(&[5, 6, 7, 8])[0..8];
        assert_eq!(&entries[0..8], fp0);
        assert_eq!(&entries[8..16], &(5u64 << 24).to_be_bytes());
        assert_eq!(&entries[16..24], fp1);
        assert_eq!(&entries[24..32], &((5u64 << 24) | 1u64).to_be_bytes());
        assert_eq!(parts[0], ((fp0[0] as u16) << 4) | ((fp0[1] as u16) >> 4));
    }

    #[test]
    fn test_gf2m_narrow_matches_generic() {
        // Narrow (degree <= 64) mul/sqr/inv must agree with the generic
        // 16-limb path on random dense moduli, including degree 64 itself.
        let mut seed = 0x9e3779b97f4a7c15u64;
        let mut next = move || {
            seed = seed.wrapping_add(0x9e3779b97f4a7c15);
            let mut z = seed;
            z = (z ^ (z >> 30)).wrapping_mul(0xbf58476d1ce4e5b9);
            z = (z ^ (z >> 27)).wrapping_mul(0x94d049bb133111eb);
            z ^ (z >> 31)
        };
        // Known irreducibles (pow-based inverse requires irreducibility).
        let cases: [(usize, [u64; 3]); 7] = [
            (2, [0b111, 0, 0]),                        // x^2+x+1
            (17, [(1 << 17) | 0b1001, 0, 0]),          // x^17+x^3+1
            (61, [(1 << 61) | 0b100111, 0, 0]),        // x^61+x^5+x^2+1
            (63, [(1 << 63) | 0b11, 0, 0]),            // x^63+x+1
            (64, [0b11011, 1, 0]),                     // x^64+x^4+x^3+x+1
            (97, [(1 << 6) | 1, 1 << (97 - 64), 0]),   // x^97+x^6+1
            (128, [0b10000111, 0, 1]),                 // x^128+x^7+x^2+x+1
        ];
        for (bits, f) in cases {
            let mut m = U512::ZERO;
            m.0[..3].copy_from_slice(&f);
            let gf = Gf2mCtx::new(bits, m).unwrap();
            // reference: generic schoolbook + reduce_1024 on raw buffers
            let reference = |a: &U512, b: &U512| {
                let mut prod = [0u64; 16];
                for i in 0..gf.limbs {
                    for j in 0..gf.limbs {
                        let p = clmul64_portable(a.0[i], b.0[j]);
                        prod[i + j] ^= p as u64;
                        prod[i + j + 1] ^= (p >> 64) as u64;
                    }
                }
                gf.reduce_1024(prod)
            };
            for _ in 0..2000 {
                let mut a = U512([next(), next(), next(), next(), 0, 0, 0, 0]);
                let mut b = U512([next(), next(), next(), next(), 0, 0, 0, 0]);
                for i in 0..4 {
                    if i * 64 >= bits {
                        a.0[i] = 0;
                        b.0[i] = 0;
                    } else if (i + 1) * 64 > bits {
                        a.0[i] &= (1u64 << (bits - i * 64)) - 1;
                        b.0[i] &= (1u64 << (bits - i * 64)) - 1;
                    }
                }
                assert_eq!(gf.mul(&a, &b), reference(&a, &b), "mul bits={bits}");
                assert_eq!(gf.sqr(&a), reference(&a, &a), "sqr bits={bits}");
                if !a.is_zero() {
                    // f is irreducible here, so every nonzero element inverts
                    let inv = gf.inv(&a).expect("inv");
                    assert_eq!(gf.mul(&a, &inv), U512::ONE, "inv bits={bits}");
                }
            }
        }
    }
}
