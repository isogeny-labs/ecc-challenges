#!/usr/bin/env python3
"""Entry point of the public worker image: start the protocol 2 worker.

Protocol 1, the original ECC2K-130 CUDA sigma-walk client, is retired. Its
state directories (state.json, dps.bin, state.ck) are refused rather than
reused, so the record they hold is preserved."""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys
import time

import preflight

# The challenge the retired protocol 1 served; state directories created for
# it keep resuming that challenge on protocol 2 unless ECC_CAMPAIGN says otherwise.
CAMPAIGN = "ecc2k-130"
LEGACY_STATE_FILES = ("state.json", "dps.bin", "state.ck", "registration.json")


def log(message: str) -> None:
    print(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), message, flush=True)


def read_api_key() -> str:
    """Accept a mounted secret file or a provider-injected environment secret.

    Each way the key can be unusable raises KeyUnavailable, a ValueError that
    carries the exit code --preflight reports, so a container that dies here
    is told apart from one that dies on the network or the campaign.
    """
    from_environment = os.environ.pop("ECC_API_KEY", None)
    key_path = Path(os.environ.get("ECC_API_KEY_FILE", "/run/secrets/ecc_api_key"))
    if from_environment is not None and key_path.is_file():
        raise preflight.KeyUnavailable(
            "provide the API key by file or environment, not both",
            preflight.EXIT_KEY_MALFORMED,
            remedy="unset ECC_API_KEY or unmount the key file")
    if from_environment is not None:
        raw = from_environment
    else:
        try:
            raw = key_path.read_text()
        except FileNotFoundError:
            raise preflight.KeyUnavailable(
                f"no API key: set ECC_API_KEY or mount one at {key_path}",
                preflight.EXIT_KEY_MISSING,
                remedy="create a key on the dashboard, then mount or export it") from None
        except OSError as exc:
            # A secret mounted for root is unreadable to the image's 10001 user.
            raise preflight.KeyUnavailable(
                f"cannot read {key_path}: {exc.strerror}", preflight.EXIT_KEY_MISSING,
                remedy="make the key file readable by the worker user") from None
    key = raw.strip()
    if not re.fullmatch(r"ecc1_[0-9a-f]{24}_[A-Za-z0-9_-]{43}", key):
        # Name the defect: a short or wrong-shaped file is a truncated copy,
        # not a revoked key, and the fix differs ("ecc login" cannot help).
        shape = ("empty" if not key else
                 f"{len(key)} characters; a key has exactly 73: ecc1_ + 24 hex + _ + 43")
        raise preflight.KeyUnavailable(
            f"contributor API key is invalid ({shape})", preflight.EXIT_KEY_MALFORMED,
            remedy="copy the whole key again from the dashboard")
    return key


# A new state directory with no ECC_CAMPAIGN starts on the same challenge as
# the installers and dashboard commands. Directories created before that
# default changed ran ecc2k-130, so they keep resuming it.
NEW_RUN_CAMPAIGN = "eccp-131"
STATE_FILES = ("state.json", "generic-state.json", "generic-registration.json")


def default_campaign(root: Path) -> str:
    if any((root / name).exists() for name in STATE_FILES):
        return CAMPAIGN
    return NEW_RUN_CAMPAIGN


def resolve_target(root: Path) -> tuple[int, str]:
    """The protocol (always 2) and campaign this state directory would start on.

    Reading only the environment and the directory's own files, so --preflight
    reports the same choice main() makes without taking it.
    """
    protocol = os.environ.get("ECC_PROTOCOL")
    if protocol == "1":
        raise preflight.ConfigurationError(
            "protocol 1 is retired; set ECC_PROTOCOL=2 (the ECC2K-130 sigma worker is no longer accepted)")
    if protocol not in (None, "2"):
        raise preflight.ConfigurationError("ECC_PROTOCOL must be 2")
    if any((root / name).exists() for name in LEGACY_STATE_FILES):
        raise preflight.StateUnusable(
            "state directory holds a retired protocol 1 run; keep it as a record and "
            "start a protocol 2 worker in a new directory", preflight.EXIT_STATE_UNUSABLE)
    campaign = (os.environ.get("ECC_CAMPAIGN") or default_campaign(root)).lower()
    return 2, campaign


def main() -> int:
    root = Path(os.environ.get("ECC_STATE_DIR", "/data"))
    root.mkdir(parents=True, exist_ok=True)
    key = read_api_key()
    _protocol, campaign = resolve_target(root)
    from generic.client import main as generic_main
    return generic_main(root, key, campaign)


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--check"]:
            from generic.check import worker_main
            raise SystemExit(worker_main())
        if sys.argv[1:] == ["--preflight"]:
            raise SystemExit(preflight.main())
        if sys.argv[1:]:
            raise preflight.ConfigurationError("usage: client.py [--check | --preflight]")
        raise SystemExit(main())
    except Exception as exc:
        code = preflight.classify(exc)
        print(f"public worker failed ({type(exc).__name__}: {exc}) "
              f"status={preflight.CODE_NAMES.get(code, 'internal_error')} exit={code}",
              file=sys.stderr)
        raise SystemExit(code)
