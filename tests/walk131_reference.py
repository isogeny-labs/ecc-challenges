"""Python reference for walks 3 and 4, mirroring worker/generic/fast131.h.

The engine and this module must agree bit for bit on every round, including
the cycle escape, whose state resets at each engine call (a lane is loaded
fresh), so a chunked run and a single run of the same steps differ only if a
cycle straddles a boundary.

Walk 4's cycle escape is the two-stage one the engine has carried since "Fix
v4 cycle escape: two-stage cycle-dependent escape and fingerprint window"
(04628e0, 2026-12-22), which replaced a single fixed escape jump that paired
with itself under the negation map and trapped production lanes for 626
billion steps without a distinguished point:

  * a HISTORY-entry fingerprint ring detects cycles of period 2..HISTORY, and
    the 2^ANCHOR_LOG2 anchor still catches longer ones;
  * FINDMIN walks once around the detected cycle keeping its least
    fingerprint, then SEEK walks back to that point;
  * the cycle leaves through one of ESCAPE_COUNT displacements, escape + k*G,
    chosen by the low byte of that least fingerprint, and the step after it is
    a table jump forced by a different byte of the same fingerprint, so one
    cycle's escape displacement cannot cancel another's.

Keep this file in step with `track_cycles`, `choose_jump`, `canonicalize` and
`begin_lane` in worker/generic/fast131.h and with the escape table built by
`prepare` in worker/generic/fast131_host.h.
"""
from __future__ import annotations

from ecc_challenges.multicurve.codec import (
    ANCHOR_LOG2, CYCLE_WINDOW, ESCAPE_COUNT, M64, WALK_V4, Record, partition_x,
)

NORMAL, FINDMIN, SEEK = 0, 1, 2
# fast131_host.h: the 32 table jumps are followed by ESCAPE_COUNT escapes.
ESCAPE_BASE = 32
# The two walk parameters come from the published descriptor rather than being
# restated here, so an engine change that the descriptor does not carry fails
# this oracle instead of going unnoticed, as the escape rewrite did.
HISTORY = CYCLE_WINDOW  # fast131.h: Lane::hist holds the last HISTORY fingerprints
U32 = 0xFFFFFFFF

_ESCAPE_TABLES: dict[tuple, tuple] = {}


def reference_round(ns, states, steps):
    """states: iterable of runtime.NativeState; returns the same type."""
    return [_lane(ns, s, steps)[0] for s in states]


def reference_negations(ns, states, steps):
    """How many times each lane's point was replaced by its negative.

    The engine keeps only the parity of this count (it is what decides the
    sign of b), so a caller that wants to know the negation map was exercised
    at all has to count here.
    """
    return [_lane(ns, s, steps)[1] for s in states]


def _escape_entries(ns):
    """The ESCAPE_COUNT jumps `prepare` appends to the table for walk 4."""
    key = (ns.id, ns.walk_version)
    cached = _ESCAPE_TABLES.get(key)
    if cached is not None:
        return cached
    inst, n = ns.instance, ns.instance.n
    point, da, db = ns.escape_jump()
    entries = []
    for _ in range(ESCAPE_COUNT):
        if point is None:
            # escape + k*G is the identity (probability ~ESCAPE_COUNT/n): the
            # engine falls back to the jump G itself, whose coefficients match.
            entries.append((inst.G, 1, 0))
        else:
            entries.append((point, da, db))
        point = inst.add(point, inst.G)
        da = (da + 1) % n
    entries = tuple(entries)
    _ESCAPE_TABLES[key] = entries
    return entries


def _lane(ns, state, steps):
    inst, n = ns.instance, ns.instance.n
    v4 = ns.walk_version == WALK_V4
    table = list(ns.table())
    if v4:
        table.extend(_escape_entries(ns))
    if any(db for _, _, db in table):
        # The engine's Params.has_db path tracks b jump by jump; this module
        # only models the production tables, where b moves by negation alone.
        raise NotImplementedError("reference walk requires db-free jumps")
    point, a, b = state.point, state.a, state.b
    count_steps, active = state.steps, state.active
    negated = 0
    mode, count, length = NORMAL, 0, 0
    fcur = fprev = anchor = target = 0
    fcur_ok = fprev_ok = anchor_ok = 0
    anchor_lo = 0
    index = 0
    hist, hist_pos, hist_count = [0] * HISTORY, 0, 0
    escape_hi, has_escape_hi = 0, 0
    if active and point is not None:
        index = partition_x(point[0])
        fprev, fprev_ok = fcur, fcur_ok
        fcur, fcur_ok = point[0] & M64, 1
        hist[0], hist_pos, hist_count = fcur, 1, 1  # seed the window
    done = 0
    while active and done < steps:
        done += 1
        # choose_jump: an infinite lane always takes jump 0 without consuming
        # a pending forced escape, as walk_batch does.
        if point is None:
            j = 0
        elif has_escape_hi:
            has_escape_hi, j = 0, escape_hi
        elif v4 and mode == SEEK:
            if fcur == target:
                mode = NORMAL
                escape_hi, has_escape_hi = (target >> 8) & 31, 1
                j = ESCAPE_BASE + (target & (ESCAPE_COUNT - 1))
            else:
                count = (count - 1) & U32
                if count == 0:
                    mode = NORMAL
                j = index
        else:
            j = index
        delta, da, db = table[j]
        point = inst.add(point, delta)
        a = (a + da) % n
        count_steps += 1
        if point is None:
            index, mode = 0, NORMAL
            fcur_ok = fprev_ok = anchor_ok = 0
            continue
        if v4 and not ns.canonical_sign(point):
            point = inst.neg(point)
            a = (-a) % n
            negated += 1
        index = partition_x(point[0])
        fprev, fprev_ok = fcur, fcur_ok
        fcur, fcur_ok = point[0] & M64, 1
        if ns.distinguished(point):
            active = 0
        if v4 and active:  # track_cycles
            fp = fcur
            if mode == NORMAL:
                for d in range(2, HISTORY + 1):
                    if hist_count < d:
                        break
                    if fp == hist[(hist_pos + HISTORY - d) % HISTORY]:
                        mode, length, count, target = FINDMIN, d, d, fp
                        break
                if mode == NORMAL and anchor_ok and fp == anchor:
                    mode = FINDMIN
                    length = (count_steps - anchor_lo) & U32
                    count, target = length, fp
            elif mode == FINDMIN:
                target = min(target, fp)
                count = (count - 1) & U32
                if count == 0:
                    mode, count = SEEK, length
            hist[hist_pos] = fp
            hist_pos = (hist_pos + 1) % HISTORY
            if hist_count < HISTORY:
                hist_count += 1
            if count_steps & ((1 << ANCHOR_LOG2) - 1) == 0:
                anchor, anchor_lo, anchor_ok = fp, count_steps & U32, 1
    if negated % 2 and b:
        b = (n - b) % n
    return type(state)(Record(state.trail_id, count_steps, point, a, b), active), negated
