"""Record format of the retired protocol 1 (ECC2K-130 sigma walk) archive.

The ingest endpoints for this protocol were removed; nothing new arrives in this
format. The constants and check_records stay because the archived batches in
ecc_public.runs / ecc_public.batches are still audited, indexed and searched for
collisions, and the status page still accounts for their work."""

from __future__ import annotations

CAMPAIGN = "ecc2k-130"
WALK_ID = "certicom-ecc2k130-frobenius-v1"
DP_WEIGHT = 32
DP_WEIGHTS = (30, 32, 34)
RECORD_BYTES = 32
MAX_BATCH_BYTES = 1024 * 1024


def check_records(data: bytes, run_id: int, dp_weight: int = DP_WEIGHT) -> int:
    if type(dp_weight) is not int or dp_weight not in DP_WEIGHTS:
        raise ValueError("unsupported sigma reporting threshold")
    if not data or len(data) > MAX_BATCH_BYTES or len(data) % RECORD_BYTES:
        raise ValueError("DP upload must contain 1..32768 whole 32-byte records")
    for pos in range(0, len(data), RECORD_BYTES):
        seed = int.from_bytes(data[pos:pos + 8], "little")
        x = int.from_bytes(data[pos + 8:pos + 32], "little")
        if seed >> 48 != run_id:
            raise ValueError("record seed does not belong to the assigned run ID")
        if x >> 131 or x.bit_count() > dp_weight or x.bit_count() & 1:
            raise ValueError(f"record is not a canonical DP{dp_weight} orbit key")
    return len(data) // RECORD_BYTES
