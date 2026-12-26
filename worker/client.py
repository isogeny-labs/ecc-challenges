#!/usr/bin/env python3
"""Entry point of the public worker image: start the protocol 2 worker.

Protocol 1, the original ECC2K-130 CUDA sigma-walk client, is retired. Its
state directories (state.json, dps.bin, state.ck) are refused rather than
reused, so the record they hold is preserved."""

from __future__ import annotations

import argparse
import json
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


# Each option sets the environment variable the worker already reads, so a
# container passing variables and a person passing flags take the same path.
OPTION_ENV = {
    "campaign": "ECC_CAMPAIGN",
    "state_dir": "ECC_STATE_DIR",
    "state_root": "ECC_STATE_ROOT",
    "key_file": "ECC_API_KEY_FILE",
    "api_url": "ECC_API_URL",
    "backend": "ECC_BACKEND",
    "gpu": "ECC_GPU",
    "threads": "OMP_NUM_THREADS",
    "walk": "ECC_WALK",
    "lanes": "ECC_LANES",
    "steps_per_round": "ECC_STEPS_PER_ROUND",
    "engine": "ECC_GENERIC_ENGINE",
    "check_out": "ECC_CHECK_OUT",
}

# The limits the worker and preflight already enforce, checked here as well so a
# mistyped option is refused before a round starts rather than part way in.
OPTION_RANGE = {"gpu": (0, 255), "threads": (1, 4096), "lanes": (1, 4096),
                "steps_per_round": (1, 1048576)}


def add_settings(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--campaign", metavar="ID",
                        help="challenge to work on, e.g. eccp-131; a state directory that "
                             "already holds a run resumes that run's challenge")
    parser.add_argument("--state-dir", metavar="DIR",
                        help="where this worker keeps its run ID and checkpoint; keep it "
                             "between restarts, one directory per worker")
    parser.add_argument("--state-root", metavar="DIR",
                        help="parent for per-challenge state directories, used when "
                             "--state-dir is not given; a native install sets ~/ecc-data")
    parser.add_argument("--key-file", metavar="PATH", help="file holding the contributor API key")
    parser.add_argument("--api-url", metavar="URL", help="gateway to upload to")

    hardware = parser.add_argument_group("hardware")
    hardware.add_argument("--backend", choices=("auto", "cpu", "cuda", "metal"),
                          help="engine to walk with (default: auto, which picks Metal on a Mac "
                               "whose engine sees a Metal device, CUDA when a GPU is visible, "
                               "else the CPU)")
    hardware.add_argument("--gpu", metavar="N",
                          help="which GPU, by index: a CUDA device, or a Metal device in the "
                               "order 'devices' lists them. One worker per GPU")
    hardware.add_argument("--threads", metavar="N",
                          help="CPU engine threads (default: every core). Ignored by the GPU "
                               "backends")
    hardware.add_argument("--engine", metavar="PATH",
                          help="the generic-engine binary to walk with")

    walk = parser.add_argument_group("algorithm and round size")
    walk.add_argument("--walk", "--algorithm", dest="walk", metavar="NAME",
                      choices=("v2", "negation"),
                      help="walk to run: v2, the adding walk, or negation, the generic negation "
                           "walk. A challenge picks its own default; a state directory that "
                           "holds a run keeps that run's walk")
    walk.add_argument("--lanes", metavar="N",
                      help="parallel walks per round. Fixed for a run once it starts")
    walk.add_argument("--steps-per-round", metavar="N",
                      help="steps between checkpoints. Fixed for a run once it starts")


def check_ranges(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    for option, (low, high) in OPTION_RANGE.items():
        value = getattr(args, option, None)
        if value is None:
            continue
        name = "--" + option.replace("_", "-")
        try:
            number = int(value)
        except ValueError:
            parser.error(f"{name} must be a whole number, not {value!r}")
        if not low <= number <= high:
            parser.error(f"{name} must be between {low} and {high}")


class Parser(argparse.ArgumentParser):
    """A rejected option is a configuration error like any other, so it leaves
    by the documented exit code rather than argparse's own 2."""

    def error(self, message: str):
        self.print_usage(sys.stderr)
        raise preflight.ConfigurationError(message, preflight.EXIT_USAGE)


def build_parser() -> argparse.ArgumentParser:
    parser = Parser(
        prog="ecc-worker", description="Run a worker on an ECC Challenges challenge.",
        epilog="Options and commands are the interface. The container recipes set the "
               "matching environment variables instead (--campaign is ECC_CAMPAIGN, and so "
               "on) and an option wins over one. The contributor key is deliberately not an "
               "option: pass --key-file, because anything in a command line is visible to "
               "other users through the process list and is kept in shell history. "
               "See https://ecc-challenges.com/docs/running-a-worker.")
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND",
                                     parser_class=Parser)
    run = commands.add_parser("run", help="walk, upload and checkpoint until stopped")
    check = commands.add_parser("check", help="check the engine against every curve and exit")
    flight = commands.add_parser("preflight", help="report whether this worker could start, and exit")
    close = commands.add_parser("close", help="retire the run in this state directory, and exit")
    for command in (run, check, flight, close):
        add_settings(command)
    check.add_argument("--out", metavar="DIR", dest="check_out",
                       help="write the check's receipt and control vectors here")
    devices = commands.add_parser("devices", help="list the backends and GPUs this engine can see")
    devices.add_argument("--engine", metavar="PATH",
                         help="the generic-engine binary to ask")
    devices.add_argument("--json", action="store_true", help="print the engine's own JSON")
    return parser


def normalise(argv: list[str]) -> list[str]:
    """Accept the forms that predate this CLI: no arguments means ``run``, and
    the container images and CI call ``--check`` and ``--preflight``."""
    if not argv:
        return ["run"]
    if argv[0] in ("--check", "--preflight"):
        return [argv[0].lstrip("-"), *argv[1:]]
    if argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        return ["run", *argv]
    return argv


def apply_settings(args: argparse.Namespace) -> None:
    for option, variable in OPTION_ENV.items():
        value = getattr(args, option, None)
        if value is not None:
            os.environ[variable] = str(value)
    # The worker reads the action from the environment; the command word is the
    # only way to ask for it from a terminal.
    if getattr(args, "command", None) == "close":
        os.environ["ECC_ACTION"] = "close"


def report_devices(args: argparse.Namespace) -> int:
    """Ask the engine what it can see, so --gpu and --backend can be chosen.

    The engine's --probe prints one JSON object: the compiled backends, the CPU
    thread count, how many CUDA devices are visible and the Metal devices by
    name. Metal device order is the order --gpu indexes.
    """
    import subprocess

    engine = args.engine or os.environ.get("ECC_GENERIC_ENGINE")
    if not engine:
        raise preflight.ConfigurationError(
            "no engine to ask: pass --engine PATH or set ECC_GENERIC_ENGINE",
            preflight.EXIT_USAGE,
            remedy="a native install points ECC_GENERIC_ENGINE at its own engine")
    try:
        probe = subprocess.run([engine, "--probe"], capture_output=True, text=True, timeout=120)
    except OSError as exc:
        raise preflight.ConfigurationError(
            f"cannot run {engine}: {exc.strerror}", preflight.EXIT_USAGE) from None
    if probe.returncode != 0:
        raise preflight.ConfigurationError(
            f"{engine} --probe failed: {probe.stderr.strip() or probe.returncode}",
            preflight.EXIT_USAGE)
    if args.json:
        print(probe.stdout.strip(), flush=True)
        return 0
    try:
        seen = json.loads(probe.stdout)
    except ValueError:
        raise preflight.ConfigurationError(
            f"{engine} --probe did not print JSON", preflight.EXIT_USAGE) from None

    backends = seen.get("backends") or []
    print(f"engine   {engine}")
    print(f"backends {', '.join(backends) if backends else 'none reported'}")
    threads = seen.get("cpu_threads")
    if threads is not None:
        openmp = "" if seen.get("openmp", True) else " (built without OpenMP)"
        print(f"cpu      {threads} threads{openmp}  --backend cpu [--threads N]")
    cuda = seen.get("cuda_devices")
    if cuda is not None:
        if cuda:
            print(f"cuda     {cuda} device{'s' if cuda != 1 else ''}, indexes "
                  f"{', '.join(str(i) for i in range(cuda))}  --backend cuda --gpu N")
        else:
            print("cuda     compiled in, no device visible")
    metal = seen.get("metal_devices")
    if metal is not None:
        if metal:
            for index, name in enumerate(metal):
                print(f"metal    --gpu {index}  {name}")
        else:
            print("metal    compiled in, no device visible")
    if cuda is None and metal is None:
        print("no GPU backend is compiled into this engine")
    return 0


def state_directory() -> Path:
    """Where to keep the run. ``ECC_STATE_DIR`` decides it when set, as in the
    container images. A native install sets ``ECC_STATE_ROOT`` instead, so that
    each challenge gets its own directory under it without naming one."""
    chosen = os.environ.get("ECC_STATE_DIR")
    if chosen:
        return Path(chosen).expanduser()
    root = os.environ.get("ECC_STATE_ROOT")
    if not root:
        return Path("/data")
    return Path(root).expanduser() / (os.environ.get("ECC_CAMPAIGN") or NEW_RUN_CAMPAIGN).lower()


def main() -> int:
    root = state_directory()
    root.mkdir(parents=True, exist_ok=True)
    key = read_api_key()
    _protocol, campaign = resolve_target(root)
    from generic.client import main as generic_main
    return generic_main(root, key, campaign)


if __name__ == "__main__":
    try:
        parser = build_parser()
        arguments = parser.parse_args(normalise(sys.argv[1:]))
        if arguments.command == "devices":
            raise SystemExit(report_devices(arguments))
        check_ranges(arguments, parser)
        apply_settings(arguments)
        if arguments.command == "check":
            from generic.check import worker_main
            raise SystemExit(worker_main())
        if arguments.command == "preflight":
            raise SystemExit(preflight.main())
        raise SystemExit(main())
    except Exception as exc:
        code = preflight.classify(exc)
        print(f"public worker failed ({type(exc).__name__}: {exc}) "
              f"status={preflight.CODE_NAMES.get(code, 'internal_error')} exit={code}",
              file=sys.stderr)
        raise SystemExit(code)
