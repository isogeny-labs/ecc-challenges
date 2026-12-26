"""Serve fixture-backed public pages locally for browser checks."""
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_catalog import application
import uvicorn

from ecc_challenges.leaderboard import LeaderboardReader


def sample_board():
    """Synthetic display values for the overall and per-challenge tables."""
    logins = ["test-alder", "test-juniper", "test-cedar", "test-larch", "test-willow"]
    now = datetime.now(timezone.utc)
    entries = [
        dict(rank=i, login=login, operations_log2=50 - i, points=2048 >> i, runs=7 - i,
             challenges=["ecc2k-130"], last_seen_at=now - timedelta(hours=i))
        for i, login in enumerate(logins, 1)
    ]
    totals = dict(entries=entries, named_total=len(entries),
                  hidden=dict(accounts=1, points=32, operations_log2=44))
    group = dict(id="ecc2k-130", name="ECC2K-130", field_bits=131, **totals)
    return dict(total_operations_log2=49.98, challenges={group["id"]: group}, **totals)


if __name__ == "__main__":
    with patch.object(LeaderboardReader, "read", return_value=sample_board()):
        uvicorn.run(application(), host="127.0.0.1",
                    port=int(os.environ.get("ECC_FRONTEND_PORT", "8765")), log_level="error")
