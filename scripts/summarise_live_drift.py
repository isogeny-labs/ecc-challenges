#!/usr/bin/env python3
"""Render a check_live_site.py receipt as GitHub job-summary Markdown.

A separate file rather than a heredoc inside .github/workflows/live-drift.yml,
so it can be tested: a summary that crashes or quietly prints nothing would
leave the workflow's verdict readable only by opening the raw log, which is the
habit this whole change exists to break.

It never fails the job. A missing or unparseable receipt means the check did
not get far enough to write one, which the workflow already reports from the
exit status; this prints that fact and exits 0 regardless.

Run:  python3 scripts/summarise_live_drift.py receipt.json >> "$GITHUB_STEP_SUMMARY"
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def summarise(receipt: dict | None, status: str | None) -> str:
    if receipt is None:
        shown = f"`{status}`" if status else "an unrecorded status"
        return ("## Live drift: could not check\n\n"
                f"The check wrote no readable receipt and exited {shown}. "
                "See the step log; this is not a drift verdict.\n")

    drift = receipt.get("drift") or []
    unreachable = receipt.get("unreachable") or []
    # Mirrors check_live_site.main()'s own mapping: drift wins over an
    # unreachable path, and an unreachable origin with no drift is "could not
    # check", never "in sync" -- a comparison that did not happen must not be
    # reported as a clean one.
    if receipt.get("behind"):
        headline = "BEHIND"
    elif unreachable:
        headline = "could not check"
    else:
        headline = "in sync"

    lines = [f"## Live drift: {headline}\n",
             f"- origin: `{receipt.get('origin', 'unknown')}`",
             f"- public paths compared: **{receipt.get('checked', 0)}**\n"]
    for row in drift:
        lines.append(f"- `{row.get('drift')}` — {row.get('detail')}")
    for row in unreachable:
        lines.append(f"- `unreachable` — `{row.get('path')}`: {row.get('error')}")
    if not drift and not unreachable:
        lines.append("The live origin serves every page this commit serves.")
    return "\n".join(lines) + "\n"


def load(path: Path) -> dict | None:
    try:
        receipt = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return receipt if isinstance(receipt, dict) else None


def main(argv: list[str]) -> int:
    path = Path(argv[1]) if len(argv) > 1 else Path("receipt.json")
    sys.stdout.write(summarise(load(path), os.environ.get("STATUS")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
