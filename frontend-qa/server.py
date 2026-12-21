"""Serve fixture-backed public pages locally for browser checks."""
import os
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_catalog import application
import uvicorn

if __name__ == "__main__":
    uvicorn.run(application(), host="127.0.0.1", port=int(os.environ.get("ECC_FRONTEND_PORT", "8765")), log_level="error")
