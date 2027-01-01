"""The suite must exercise this checkout, not a copy installed in the runner.

A self-hosted runner carries its Python between jobs, so an `ecc_challenges`
installed by some earlier job can sit in site-packages for months. With
conftest appending `src` to sys.path rather than inserting it, that copy won
every import and the suite silently tested it: on wrx90-10 (2026-12-31) the
worker tests failed to collect with `cannot import name 'namespace_for_id'`
against a module nobody had edited, and the same suite was green on every
developer machine, where `pip install -e .` makes the installed copy *be* the
repository.

These two checks fail loudly instead, and name what is wrong.
"""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _from_repository(module) -> bool:
    return Path(module.__file__).resolve().is_relative_to((ROOT / "src").resolve())


def test_ecc_challenges_is_imported_from_this_checkout():
    import ecc_challenges.multicurve.codec as codec

    assert _from_repository(codec), (
        f"imported {codec.__file__}, which is outside {ROOT / 'src'}: this run "
        "tested an installed copy, not the repository. Check that "
        "worker/tests/conftest.py still puts src ahead of site-packages."
    )


def test_the_worker_modules_come_from_this_checkout():
    import client
    import generic.runtime as runtime

    for module in (client, runtime):
        path = Path(module.__file__).resolve()
        assert path.is_relative_to((ROOT / "worker").resolve()), (
            f"imported {path}, which is outside {ROOT / 'worker'}"
        )
