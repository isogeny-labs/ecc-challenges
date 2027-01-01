"""Fixed-width, full affine DP witnesses for every published Certicom curve.

Widths are constant inside a namespace. No binary-field sign convention or
machine integer width is implicit in the wire representation.
"""

from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
import struct
from uuid import UUID

from . import _rust_accel
from .instances import get_instance

MAX_BATCH_BYTES = 1024 * 1024
# Per-curve DP bits: expected rho steps E = sqrt(pi*n/2) for this walk (no
# automorphism quotient). With up to 2**PLANNED_WALKS_BITS walks running at
# once, d = floor(log2 E) - PLANNED_WALKS_BITS - 7 keeps the steps left in
# unfinished walks under 1% of E, and a curve needs about 2**(PLANNED_WALKS_BITS
# + 7) DPs. MAX_DP_BITS caps the large curves, where the DP count then grows.
PLANNED_WALKS_BITS = 16
MAX_DP_BITS = 34
MAX_TRAIL_STEPS = 1 << 48
PREFIX = struct.Struct("<QQ")

# Walk versions. V2 is the published SHA-256 walk and stays valid for every
# curve and for every run already registered under it. V3 and V4 read the
# partition and the DP test from bits of x (no hash) and are defined only for
# the two 131-bit Certicom curves; V4 also walks the classes {P, -P}.
WALK_V2, WALK_V3, WALK_V4, WALK_V5 = 2, 3, 4, 5
WALK_NEGATION = "certicom-affine-negation-class32-v1"
WALK_IDS = {
    WALK_V2: "certicom-affine-radding32-v2",
    WALK_V3: "certicom-affine-radding32-xonly-v3",
    WALK_V4: "certicom-affine-radding32-negmap-v4",
    WALK_V5: WALK_NEGATION,
}
WALK_V2_ID = WALK_IDS[WALK_V2]
WALKS = tuple(WALK_IDS.values())
WALK_VERSION_BY_ID = {identity: version for version, identity in WALK_IDS.items()}
NEGATION_PARAMETERS = {
    "lookahead_attempts": 4,
    "cycle_window": 32,
    "cycle_check_period": 4,
    "escape_multiplier_max": 65535,
}
FAST_WALK_CAMPAIGNS = ("ecc2-131", "eccp-131")
# Walk descriptors that runs were registered under before a correction, newest
# first. A descriptor is hashed into the namespace id and the id seeds every
# trail start, so correcting one mints a different namespace. Without the entry
# here `pinned_namespace` would rebuild a run that is already going to the
# corrected id, the gateway's manifest check would stop matching, and that run
# would answer 503 for the rest of its life -- its stored DPs derive their
# starts from the id it registered under. Each entry names a walk and the
# fields as that revision spelled them, verbatim: an interpolated constant that
# later changes must not change the history.
SUPERSEDED_WALKS = (
    {
        # Replaced 2026-12-30. It described the single fixed escape jump that
        # worker/generic/fast131.h stopped using on 2026-12-22 (04628e0), which
        # pairs with itself under the negation map; the walk the engine runs
        # had been the two-stage one since then under this same descriptor.
        "walk": "certicom-affine-radding32-negmap-v4",
        "fields": {
            "cycle_escape": "2-cycles and cycles revisiting a 2^10-step anchor "
                            "leave through the escape jump at the cycle's least "
                            "x low word; cycle state resets each engine round",
        },
    },
)
DEFAULT_WALKS = {campaign: WALK_V4 for campaign in FAST_WALK_CAMPAIGNS}
PARTITION_MULTIPLIER = 0x9E3779B97F4A7C15
TABLE_LOG2 = 5
DP_SHIFT = 64  # walks 3/4: the DP test reads x bits DP_SHIFT .. DP_SHIFT + dp_bits - 1
ANCHOR_LOG2 = 10
# Walk 4's cycle escape, as worker/generic/fast131.h implements it. These are
# part of the published walk: they are quoted in the descriptor below, which is
# hashed into the namespace id, and tests/walk131_reference.py imports them, so
# a change here that the engine does not share fails that oracle.
CYCLE_WINDOW = 16   # a fingerprint seen again this recently is a cycle of that period
ESCAPE_COUNT = 256  # escape displacements: escape_jump + k*G for k < ESCAPE_COUNT
M64 = (1 << 64) - 1


def canonical(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def expected_steps_log2(order: int, walk: int = WALK_V2) -> float:
    # Walks 4 and 5 quotient by negation. Walk 5 also accepts its public ID.
    factor = math.pi / 4 if walk in (WALK_V4, WALK_V5, WALK_NEGATION) else math.pi / 2
    return (math.log2(order) + math.log2(factor)) / 2


def dp_bits_for(order: int, walk: int = WALK_V2) -> int:
    return max(1, min(MAX_DP_BITS,
                      math.floor(expected_steps_log2(order, walk)) - PLANNED_WALKS_BITS - 7))


def partition_x(x: int) -> int:
    """V3/V4 jump index: top bits of a multiplicative hash of x's low word."""
    return ((x & M64) * PARTITION_MULTIPLIER & M64) >> (64 - TABLE_LOG2)


def derive_scalar(domain: bytes, order: int, *, nonzero: bool = False) -> int:
    """Uniform rejection sampling over the entire subgroup width."""
    width = (order.bit_length() + 7) // 8
    mask = (1 << order.bit_length()) - 1
    for counter in range(1 << 16):
        value = int.from_bytes(hashlib.shake_256(
            domain + counter.to_bytes(4, "big")
        ).digest(width), "big") & mask
        if value < order and (value != 0 or not nonzero):
            return value
    raise RuntimeError("scalar rejection sampler exhausted")


@dataclass(frozen=True)
class Record:
    trail_id: int
    steps: int
    point: tuple[int, int] | None
    a: int
    b: int


class Namespace:
    def __init__(self, campaign: str, dp_bits: int | None = None, walk_version: int | str | None = None,
                 *, walk: str | None = None, instance=None):
        self.instance = instance if instance is not None else get_instance(campaign)
        if walk is not None:
            if walk_version is not None:
                raise ValueError("specify only one walk selector")
            walk_version = walk
        if isinstance(walk_version, str):
            walk_version = WALK_VERSION_BY_ID.get(walk_version)
            if walk_version is None:
                raise ValueError("unknown walk version")
        if walk_version is None:
            walk_version = DEFAULT_WALKS.get(self.instance.id, WALK_V2)
        if walk_version not in WALK_IDS:
            raise ValueError("unknown walk version")
        if walk_version not in (WALK_V2, WALK_V5) and self.instance.id not in FAST_WALK_CAMPAIGNS:
            raise ValueError("walks 3 and 4 are defined only for the 131-bit Certicom curves")
        self.walk_version = walk_version
        self.negation = walk_version in (WALK_V4, WALK_V5)
        self.dp_shift = DP_SHIFT  # tests of toy groups narrower than 64 bits lower it
        if dp_bits is None:
            dp_bits = dp_bits_for(self.instance.n, walk_version)
        if type(dp_bits) is not int or not 1 <= dp_bits <= 40:
            raise ValueError("distinguished bits must be between 1 and 40")
        campaign = self.instance.id
        self.campaign = campaign
        self.dp_bits = dp_bits
        self.field_bytes = self.instance.field_bytes
        self.scalar_bytes = self.instance.scalar_bytes
        self.record_bytes = PREFIX.size + 2 * self.field_bytes + 2 * self.scalar_bytes
        # A nonzero G multiple guarantees each jump is finite. The point map is
        # shared by all trails; the independently seeded b coefficient is kept.
        self.coefficients = tuple(
            (derive_scalar(
                f"ecc-radding32-v1:{self.instance.instance_sha256}:{i}".encode()
                , self.instance.n, nonzero=True), 0)
            for i in range(32)
        )
        if walk_version == WALK_V2:
            self.walk = {
                "id": WALK_IDS[WALK_V2],
                "partition": "sha256(x-field-bytes-BE||y-field-bytes-BE)-first-byte-low-5-bits; infinity-zero",
                "distinguished": "finite-sha256(x-field-bytes-BE||y-field-bytes-BE)-trailing-dp-bits-zero",
                "native_job": "ECCJOB03",
                "dp_bits": dp_bits,
                "seed_derivation": "shake256-full-width-rejection-domain-run-uuid-trail-counter-v1",
                "jump_coefficients": [[hex(a), hex(b)] for a, b in self.coefficients],
                "automorphism_quotient": "none",
                "max_trail_steps": MAX_TRAIL_STEPS,
            }
        elif walk_version in (WALK_V3, WALK_V4):
            # One extra coefficient is the V4 escape jump, derived like the others.
            self.escape = (derive_scalar(
                f"ecc-radding32-v1:{self.instance.instance_sha256}:32".encode(),
                self.instance.n, nonzero=True), 0)
            self.walk = {
                "id": WALK_IDS[walk_version],
                "partition": "jump=((x mod 2^64)*0x9e3779b97f4a7c15 mod 2^64)>>59; infinity-zero",
                "distinguished": "finite-bits-64..64+dp_bits-1-of-x-zero",
                "native_job": "ECCJOB04",
                "dp_bits": dp_bits,
                "seed_derivation": "shake256-full-width-rejection-domain-run-uuid-trail-counter-v1",
                "jump_coefficients": [[hex(a), hex(b)] for a, b in self.coefficients],
                "automorphism_quotient": "none" if walk_version == WALK_V3 else "negation",
                "max_trail_steps": MAX_TRAIL_STEPS,
            }
            if walk_version == WALK_V4:
                self.walk.update({
                    "canonical_point": "y-not-greater-than-its-negation (prime: y<=(p-1)/2; binary: y<=x^y)",
                    "negation_coefficients": "a and b are negated with the point, so aG+bQ equals the stored point exactly",
                    "escape_jump": [hex(self.escape[0]), hex(self.escape[1])],
                    "cycle_escape": (
                        f"a fingerprint is the low 64 bits of x. One seen again within "
                        f"the last {CYCLE_WINDOW} steps is a cycle of that period; one "
                        f"equal to the 2^{ANCHOR_LOG2}-step anchor is a longer cycle. The "
                        f"lane walks once round it keeping the least fingerprint f, "
                        f"returns to f, then escapes in two stages: add (a + f mod "
                        f"{ESCAPE_COUNT})*G for the escape_jump coefficient a, and take "
                        f"table jump (f >> 8) mod {1 << TABLE_LOG2} on the step after, in "
                        f"place of the one x selects. One fixed displacement D will not "
                        f"do: -(-(P + D) + D) = P pairs it with itself under the negation "
                        f"map, so cycles trap each other in pairs. Cycle state resets each "
                        f"engine round"
                    ),
                })
        else:
            self.walk = {
                "id": WALK_NEGATION,
                "class_representative": "of {P,-P} the point with the smaller y as an unsigned integer (prime: min(y,p-y); binary: min(y,x^y)); y=-y is its own representative",
                "partition": "sha256(x-field-bytes-BE||y-field-bytes-BE of the class representative)-first-byte-low-5-bits; infinity-zero",
                "distinguished": "finite-sha256(x-field-bytes-BE||y-field-bytes-BE of the class representative)-trailing-dp-bits-zero",
                "coefficients": "R=aG+bQ for the stored representative; (a,b) negated mod n whenever the representative is the negative of the computed point",
                "cycle_handling": {
                    "technique": "2-cycle look-ahead plus periodic cycle check; a detected cycle is left from its smallest-fingerprint member by adding c*G with c = 1 + (fingerprint>>5) mod escape_multiplier_max, (a,b)->(a+c,b), a deterministic function of the cycle",
                    **NEGATION_PARAMETERS,
                },
                "native_job": "ECCJOB04", "dp_bits": dp_bits,
                "seed_derivation": "shake256-full-width-rejection-domain-run-uuid-trail-counter-v1",
                "jump_coefficients": [[hex(a), hex(b)] for a, b in self.coefficients],
                "automorphism_quotient": "negation", "max_trail_steps": MAX_TRAIL_STEPS,
            }
        self.binding = {
            "protocol": 2, "campaign": campaign,
            "instance_sha256": self.instance.instance_sha256,
            "walk": self.walk,
            "codec": {"id": "affine-xy-ab-v1", "coordinate_order": "big",
                      "prefix": "uint64le-trail-id,uint64le-steps",
                      "field_bytes": self.field_bytes, "scalar_bytes": self.scalar_bytes,
                      "record_bytes": self.record_bytes},
        }
        self._bind_identity()
        self._coord_limit = (
            self.instance.modulus if self.instance.field_kind == "prime" else 1 << self.instance.bits
        )
        self._prime_half_modulus = (
            (self.instance.modulus - 1) // 2 if self.instance.field_kind == "prime" else 0
        )
        self._dp_mask = (1 << self.dp_bits) - 1

    def _bind_identity(self) -> None:
        """Set the id and every value cached from it.

        `_start_prefix` and `_public_canonical` are caches of the id and the
        binding, so whatever changes one has to come through here. Setting the
        id alone leaves a superseded namespace deriving the *current*
        namespace's trail starts -- so the points a pinned run uploaded no
        longer match the starts they were checked against -- and answering the
        gateway's manifest comparison with the current manifest, which is a 503
        for every request that run makes for the rest of its life.
        """
        self.id = hashlib.sha256(canonical(self.binding)).hexdigest()
        self._id_bytes = bytes.fromhex(self.id)
        self._start_prefix = b"ecc-start-v2:" + self._id_bytes
        self._public_canonical = canonical(self.public())

    def _supersede(self, fields: dict) -> None:
        """Restore an earlier revision of this walk's descriptor and re-derive
        the id from it. Only the rebuild paths below call this: `binding` holds
        the same dict as `walk`, and the id a run registered under is the one
        its trail starts come from."""
        self.walk.update(fields)
        self._bind_identity()

    def public(self) -> dict:
        return {**self.binding, "namespace_id": self.id, "instance": self.instance.public(),
                "max_batch_bytes": MAX_BATCH_BYTES,
                "backends": ["cpu", "cuda"]}

    def point_key(self, record: Record) -> bytes:
        x, y = record.point
        fb = self.field_bytes
        return x.to_bytes(fb, "big") + y.to_bytes(fb, "big")

    def witness(self, record: Record) -> bytes:
        sb = self.scalar_bytes
        return record.a.to_bytes(sb, "big") + record.b.to_bytes(sb, "big")

    def canonical_sign(self, point: tuple[int, int]) -> bool:
        """True if the point is the representative of {P, -P} that V4 stores."""
        x, y = point
        if self.instance.field_kind == "prime":
            return y <= self._prime_half_modulus
        return (x ^ y) >= y

    def selector(self, point: tuple[int, int]) -> bytes:
        if self.walk_version == WALK_V5:
            point = self.canonical_point(point)[0]
        x, y = point
        fb = self.field_bytes
        return hashlib.sha256(x.to_bytes(fb, "big") + y.to_bytes(fb, "big")).digest()

    def canonical_point(self, point):
        """Return the smaller-y member of {P, -P} and whether it was negated."""
        if point is None:
            return None, False
        negative = self.instance.neg(point)
        if negative[1] < point[1]:
            return negative, True
        return tuple(point), False

    def negate_coefficients(self, a: int, b: int) -> tuple[int, int]:
        n = self.instance.n
        return (-a) % n, (-b) % n

    def partition(self, point: tuple[int, int] | None) -> int:
        if point is None:
            return 0
        if self.walk_version in (WALK_V3, WALK_V4):
            return partition_x(point[0])
        return self.selector(point)[0] & 31

    def distinguished(self, point: tuple[int, int] | None) -> bool:
        if point is None:
            return False
        if self.walk_version in (WALK_V3, WALK_V4):
            return (point[0] >> self.dp_shift) & self._dp_mask == 0
        return int.from_bytes(self.selector(point)[-5:], "big") & self._dp_mask == 0

    def encode(self, record: Record) -> bytes:
        self.check_record(record)
        return PREFIX.pack(record.trail_id, record.steps) + self.point_key(record) + self.witness(record)

    def check_record(self, record: Record) -> None:
        if (type(record.trail_id) is not int or type(record.steps) is not int
                or not 0 <= record.trail_id < 1 << 64 or not 1 <= record.steps <= MAX_TRAIL_STEPS):
            raise ValueError("invalid trail identity or step count")
        if not isinstance(record.point, tuple) or len(record.point) != 2:
            raise ValueError("DP witness must be a finite affine coordinate pair")
        x, y = record.point
        limit = self._coord_limit
        if type(x) is not int or type(y) is not int or not (0 <= x < limit and 0 <= y < limit):
            raise ValueError("noncanonical affine coordinate")
        n = self.instance.n
        if (type(record.a) is not int or type(record.b) is not int
                or not 0 <= record.a < n or not 0 <= record.b < n):
            raise ValueError("noncanonical subgroup coefficient")
        if self.walk_version == WALK_V5:
            rep, negated = self.canonical_point(record.point)
            fb = self.field_bytes
            digest = hashlib.sha256(rep[0].to_bytes(fb, "big") + rep[1].to_bytes(fb, "big")).digest()
            if int.from_bytes(digest[-5:], "big") & self._dp_mask != 0:
                raise ValueError("point does not satisfy the namespace DP predicate")
            if negated:
                raise ValueError("point is not the canonical class representative")
            return
        if not self.distinguished(record.point):
            raise ValueError("point does not satisfy the namespace DP predicate")
        if self.walk_version == WALK_V4 and not self.canonical_sign(record.point):
            raise ValueError("point is not the canonical representative of its +/- class")

    def validate_records_bytes(self, data: bytes, *, max_bytes: int | None = MAX_BATCH_BYTES) -> int:
        """Validate canonical record structure and DP predicates without building Record lists."""
        if not data or (max_bytes is not None and len(data) > max_bytes) or len(data) % self.record_bytes:
            raise ValueError("batch must contain whole namespace records within the byte limit")
        if _rust_accel.decode_check_v2_batch(
            self.instance._rust_handle,
            self.walk_version,
            self.dp_bits,
            self.dp_shift,
            self.field_bytes,
            self.scalar_bytes,
            data,
        ):
            return len(data) // self.record_bytes
        self.decode(data)
        return len(data) // self.record_bytes

    def decode(self, data: bytes) -> list[Record]:
        rb = self.record_bytes
        if not data or len(data) > MAX_BATCH_BYTES or len(data) % rb:
            raise ValueError("batch must contain whole namespace records within the byte limit")
        fb = self.field_bytes
        sb = self.scalar_bytes
        p_size = PREFIX.size
        o_y = p_size + fb
        o_a = o_y + fb
        o_b = o_a + sb
        unpack = PREFIX.unpack_from
        from_bytes = int.from_bytes

        if _rust_accel.decode_check_v2_batch(
            self.instance._rust_handle,
            self.walk_version,
            self.dp_bits,
            self.dp_shift,
            fb,
            sb,
            data,
        ):
            result = []
            append = result.append
            for offset in range(0, len(data), rb):
                trail, steps = unpack(data, offset)
                x = from_bytes(data[offset + p_size:offset + o_y], "big")
                y = from_bytes(data[offset + o_y:offset + o_a], "big")
                a = from_bytes(data[offset + o_a:offset + o_b], "big")
                b = from_bytes(data[offset + o_b:offset + rb], "big")
                append(Record(trail, steps, (x, y), a, b))
            return result

        limit = self._coord_limit
        n = self.instance.n
        dp_mask = self._dp_mask
        wv = self.walk_version
        dp_shift = self.dp_shift
        sha256 = hashlib.sha256
        result = []
        append = result.append
        for offset in range(0, len(data), rb):
            trail, steps = unpack(data, offset)
            if not 1 <= steps <= MAX_TRAIL_STEPS:
                raise ValueError("invalid trail identity or step count")
            x = from_bytes(data[offset + p_size:offset + o_y], "big")
            y = from_bytes(data[offset + o_y:offset + o_a], "big")
            if x >= limit or y >= limit:
                raise ValueError("noncanonical affine coordinate")
            a = from_bytes(data[offset + o_a:offset + o_b], "big")
            b = from_bytes(data[offset + o_b:offset + rb], "big")
            if a >= n or b >= n:
                raise ValueError("noncanonical subgroup coefficient")
            pt = (x, y)
            if wv == WALK_V2:
                if from_bytes(sha256(data[offset + p_size:offset + o_a]).digest()[-5:], "big") & dp_mask != 0:
                    raise ValueError("point does not satisfy the namespace DP predicate")
            elif wv in (WALK_V3, WALK_V4):
                if (x >> dp_shift) & dp_mask != 0:
                    raise ValueError("point does not satisfy the namespace DP predicate")
                if wv == WALK_V4 and not self.canonical_sign(pt):
                    raise ValueError("point is not the canonical representative of its +/- class")
            else:
                rep, negated = self.canonical_point(pt)
                digest = sha256(rep[0].to_bytes(fb, "big") + rep[1].to_bytes(fb, "big")).digest()
                if from_bytes(digest[-5:], "big") & dp_mask != 0:
                    raise ValueError("point does not satisfy the namespace DP predicate")
                if negated:
                    raise ValueError("point is not the canonical class representative")
            append(Record(trail, steps, pt, a, b))
        return result

    def verify(self, record: Record) -> None:
        self.check_record(record)
        if not self.instance.on_curve(record.point):
            raise ValueError("point is not on the assigned curve")
        if not self.instance.mul2_equals(record.a, record.b, record.point):
            raise ValueError("point does not equal aG+bQ")

    @lru_cache(maxsize=1)
    def table(self) -> tuple:
        return tuple((self.instance.mul(a, self.instance.G), a, b) for a, b in self.coefficients)

    def escape_jump(self) -> tuple:
        """The V4 escape jump (point, da, db)."""
        a, b = self.escape
        return (self.instance.mul(a, self.instance.G), a, b)

    def _start_seed(self, run_id: str | UUID, trail_id: int, counter: int) -> bytes:
        run_bytes = run_id.bytes if isinstance(run_id, UUID) else UUID(str(run_id)).bytes
        if type(trail_id) is not int or not 0 <= trail_id < 1 << 64:
            raise ValueError("trail ID out of range")
        return self._start_prefix + run_bytes + trail_id.to_bytes(8, "little") + bytes([counter])

    def start(self, run_id: str | UUID, trail_id: int) -> Record:
        for counter in range(256):
            seed = self._start_seed(run_id, trail_id, counter)
            a = derive_scalar(seed + b"a", self.instance.n)
            b = derive_scalar(seed + b"b", self.instance.n, nonzero=True)
            point = self.instance.mul2(a, b)
            if point is not None:
                if self.walk_version == WALK_V5:
                    point, negated = self.canonical_point(point)
                    if negated:
                        a, b = self.negate_coefficients(a, b)
                # Starts are not DP records: steps=0 and no DP requirement.
                return Record(trail_id, 0, point, a, b)
        raise RuntimeError("unable to derive a finite trail start")

    def check_trail(self, record: Record, run_id: str | UUID) -> None:
        """Jumps add only multiples of G, so b is fixed for a whole trail: a DP
        must carry the b of the start this run's trail ID derives."""
        # The V4 negation map flips the sign of b with the point, so a trail's
        # b is the start's b or its negative.
        n = self.instance.n
        rb = record.b
        seed = self._start_seed(run_id, record.trail_id, 0)
        b0 = derive_scalar(seed + b"b", n, nonzero=True)
        if rb == b0 or (self.negation and rb == (n - b0) % n):
            return
        # Counter 0 yields the point at infinity with probability ~1/n; only
        # then does the start use a later counter.
        b_start = self.start(run_id, record.trail_id).b
        if rb != b_start and not (self.negation and rb == (n - b_start) % n):
            raise ValueError("DP b does not match its trail start")

    def _solve(self, sign: int, pairs):
        n = self.instance.n
        (a1, b1), (a2, b2) = pairs
        if sign == 1:
            numerator, denominator = (a1 - a2) % n, (b2 - b1) % n
        else:
            numerator, denominator = (-(a1 + a2)) % n, (b1 + b2) % n
        if not denominator:
            return "degenerate", "coefficient difference has zero target denominator", None
        try:
            value = numerator * pow(denominator, -1, n) % n
        except ValueError:
            return "degenerate", "coefficient difference has a noninvertible denominator", None
        if self.instance.mul(value, self.instance.G) == self.instance.Q:
            return "verified", "recovered scalar independently satisfies dG = Q", value
        return "rejected", "recovered scalar does not satisfy dG = Q", None

    def solve_collision(self, point, pairs):
        """Solve two coefficient witnesses for the same stored point."""
        return (*self._solve(1, pairs), 1)

    def solve_class_collision(self, first, second):
        """Solve records with equal points, or opposite points for walk 5."""
        (r1, a1, b1), (r2, a2, b2) = first, second
        if r1 == r2:
            sign = 1
        elif self.walk_version == WALK_V5 and r1 == self.instance.neg(r2):
            sign = -1
        else:
            raise ValueError("points are not in one negation class" if self.negation else "points differ")
        return (*self._solve(sign, ((a1, b1), (a2, b2))), sign)


@lru_cache(maxsize=96)
def _namespace(campaign: str, dp_bits: int, walk_version: int) -> Namespace:
    return Namespace(campaign, dp_bits, walk_version)


def namespace(campaign: str, dp_bits: int | None = None, walk_version: int | str | None = None) -> Namespace:
    """One shared object per (campaign, DP bits, walk), however the caller spells the defaults."""
    instance = get_instance(campaign)
    if walk_version is None:
        walk_version = DEFAULT_WALKS.get(instance.id, WALK_V2)
    if isinstance(walk_version, str):
        walk_version = WALK_VERSION_BY_ID.get(walk_version)
        if walk_version is None:
            raise ValueError("unknown walk version")
    if dp_bits is None and walk_version in WALK_IDS:
        dp_bits = dp_bits_for(instance.n, walk_version)
    return _namespace(campaign, dp_bits, walk_version)


@lru_cache(maxsize=96)
def _superseded(campaign: str, dp_bits: int, version: int) -> tuple[Namespace, ...]:
    """This walk's namespace under each descriptor revision it has had.

    Shared and read-only, like `_namespace`: the gateway rebuilds a pinned run
    on every request it makes, and each Namespace costs 33 scalar derivations.
    """
    rebuilt = []
    for revision in SUPERSEDED_WALKS:
        if revision["walk"] != WALK_IDS.get(version):
            continue
        # Not the shared current object: _supersede rewrites what it is given.
        older = Namespace(campaign, dp_bits, version)
        older._supersede(revision["fields"])
        rebuilt.append(older)
    return tuple(rebuilt)


def pinned_namespace(campaign: str, manifest: dict) -> Namespace:
    """Rebuild the namespace a run or batch was pinned to, so runs registered
    under an earlier DP setting -- or under an earlier revision of the walk's
    own descriptor -- keep verifying after the default changes."""
    walk = manifest.get("walk") if isinstance(manifest, dict) else None
    dp_bits = walk.get("dp_bits") if isinstance(walk, dict) else None
    if type(dp_bits) is not int:
        raise ValueError("pinned manifest has no DP bit count")
    # Manifests written before walk versions existed carry the V2 id.
    version = WALK_VERSION_BY_ID.get(walk.get("id"))
    if version is None:
        raise ValueError("pinned manifest names an unknown walk")
    current = namespace(campaign, dp_bits, version)
    if canonical(current.public()) == canonical(manifest):
        return current
    pinned = canonical(manifest)
    for older in _superseded(campaign, dp_bits, version):
        if canonical(older.public()) == pinned:
            return older
    # No revision reproduces it: hand back the current one and let the caller
    # compare, as it did before superseded descriptors existed.
    return current


def superseded_namespaces(campaign: str, dp_bits: int | None = None,
                          walk_version: int | str | None = None) -> tuple[Namespace, ...]:
    """Every earlier revision of this walk's descriptor, as namespaces.

    Runs registered before a descriptor was corrected are still on these, and
    the points they have uploaded take their trail starts from these ids.
    """
    current = namespace(campaign, dp_bits, walk_version)
    return _superseded(campaign, current.dp_bits, current.walk_version)


def namespace_for_id(campaign: str, namespace_id: str) -> Namespace | None:
    """The namespace with this id, under any walk or descriptor revision.

    A saved run names its namespace by id alone, so this is how a worker finds
    the walk -- and the trail starts -- it registered with.
    """
    for version in WALK_IDS:
        try:
            dp_bits = dp_bits_for(get_instance(campaign).n, version)
            candidates = [namespace(campaign, dp_bits, version)]
        except (KeyError, ValueError):  # walk not defined for this curve
            continue
        candidates += list(_superseded(campaign, dp_bits, version))
        for candidate in candidates:
            if candidate.id == namespace_id:
                return candidate
    return None
