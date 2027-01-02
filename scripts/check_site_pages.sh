#!/usr/bin/env bash
# Assert that a deployed release serves the public catalogue, not merely a 200.
#
# scripts/site_deploy.sh polls /health after promoting the new images, and
# /health is {"ok":true} and nothing else: a build that boots and serves the
# wrong content -- a template regression, a catalogue rule that links the wrong
# pages, a challenge shown with the wrong solved/open state -- passes it. This
# script checks the two pages that carry the catalogue, /status and /, against
# the release's own challenge list, so such a build fails the deploy and is
# rolled back instead of being promoted silently.
#
# The expected counts come from the release being deployed
# (src/ecc_challenges/catalog.py, read with the system python3 and no
# third-party imports), never from constants kept here, so adding or retiring a
# challenge needs no edit to this file.
#
# What is asserted, per page:
#   /         200, HTML, one <a class="rung"> per challenge, a /results/ link
#             for exactly the solved challenges, a /challenges/ link for every
#             open one.
#   /status   200, the challenge-status table present, one row per challenge,
#             exactly the solved ones in the solved state.
#   /health   200 and {"ok":true} -- kept, so this script alone is a complete
#             post-deploy check.
#
# Both catalogue pages render without a database (they fall back to their
# "unavailable" form), so a database outage during a deploy does not fail this
# check: the counts below come from the catalogue, not from live figures.
#
# Usage:
#   check_site_pages.sh --source DIR [--origin URL] [--resolve HOST:PORT:ADDR]
#
#   --source   the release checkout, i.e. the directory holding src/
#   --origin   default https://ecc-challenges.com
#   --resolve  passed to curl --resolve, so the deployed host can be reached on
#              the loopback address without going out to DNS (as site_deploy.sh
#              does for /health)
#
# Exit status 0 when the release serves the catalogue, 1 when it does not.
set -euo pipefail

SOURCE=
ORIGIN=https://ecc-challenges.com
RESOLVE=

while [ $# -gt 0 ]; do
  case "$1" in
    --source) SOURCE="$2"; shift 2 ;;
    --origin) ORIGIN="$2"; shift 2 ;;
    --resolve) RESOLVE="$2"; shift 2 ;;
    *) echo "check_site_pages: unknown argument $1" >&2; exit 2 ;;
  esac
done
[ -n "$SOURCE" ] || { echo "check_site_pages: --source DIR is required" >&2; exit 2; }
[ -d "$SOURCE/src/ecc_challenges" ] || {
  echo "check_site_pages: $SOURCE does not hold src/ecc_challenges" >&2; exit 2; }

# The release's own challenge list: identifiers, not a count kept in this file.
expectations=$(python3 - "$SOURCE/src" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from ecc_challenges.catalog import CHALLENGES  # stdlib-only import

solved = [c.id for c in CHALLENGES if c.solved_in_2009]
openc = [c.id for c in CHALLENGES if not c.solved_in_2009]
print(len(CHALLENGES))
print(" ".join(solved))
print(" ".join(openc))
PY
)
total=$(printf '%s\n' "$expectations" | sed -n 1p)
solved_ids=$(printf '%s\n' "$expectations" | sed -n 2p)
open_ids=$(printf '%s\n' "$expectations" | sed -n 3p)
solved_count=$(printf '%s\n' "$solved_ids" | wc -w | tr -d ' ')
open_count=$(printf '%s\n' "$open_ids" | wc -w | tr -d ' ')

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
failures=0

fail() { echo "  FAIL $*"; failures=$((failures + 1)); }

fetch() {  # fetch <path> <file>; prints the status code
  local args=(-sS --max-time 20 -o "$2" -w '%{http_code}')
  if [ -n "$RESOLVE" ]; then args+=(--resolve "$RESOLVE"); fi
  curl "${args[@]}" "$ORIGIN$1" || echo 000
}

# grep -c counts lines, and these pages are served with little whitespace, so
# count matches instead: -o prints one per line.
count() { { grep -o -- "$2" "$1" || true; } | wc -l | tr -d ' '; }

echo "check_site_pages: $ORIGIN against $SOURCE ($total challenges, $solved_count solved, $open_count open)"

# ---------------------------------------------------------------- /health ---
code=$(fetch /health "$work/health")
[ "$code" = 200 ] || fail "/health answered $code"
grep -q '"ok":[[:space:]]*true' "$work/health" ||
  fail "/health did not answer the ok document"

# --------------------------------------------------------------------- / ---
code=$(fetch / "$work/home")
if [ "$code" != 200 ]; then
  fail "/ answered $code"
else
  rungs=$(count "$work/home" '<a class="rung')
  [ "$rungs" = "$total" ] || fail "/ shows $rungs challenge rows, expected $total"
  for id in $solved_ids; do
    n=$(count "$work/home" "href=\"/results/$id\"")
    [ "$n" = 1 ] || fail "/ links /results/$id $n times, expected 1"
  done
  for id in $open_ids; do
    n=$(count "$work/home" "href=\"/results/$id\"")
    [ "$n" = 0 ] || fail "/ links /results/$id, but $id is open"
    n=$(count "$work/home" "href=\"/challenges/$id\"")
    [ "$n" -ge 1 ] || fail "/ does not link /challenges/$id"
  done
  results=$(count "$work/home" 'href="/results/')
  [ "$results" = "$solved_count" ] ||
    fail "/ carries $results result links, expected $solved_count"
fi

# --------------------------------------------------------------- /status ---
code=$(fetch /status "$work/status")
if [ "$code" != 200 ]; then
  fail "/status answered $code"
else
  tables=$(count "$work/status" '<table class="challenge-status')
  [ "$tables" = 1 ] || fail "/status has $tables challenge-status tables, expected 1"
  solved_rows=$(count "$work/status" '<tr class="solved"')
  [ "$solved_rows" = "$solved_count" ] ||
    fail "/status shows $solved_rows solved rows, expected $solved_count"
  # An open challenge is "open" once there is live work on it and
  # "not-started" before that, so only their sum is fixed by the catalogue.
  open_rows=$(( $(count "$work/status" '<tr class="open"') +
                $(count "$work/status" '<tr class="not-started"') ))
  [ "$open_rows" = "$open_count" ] ||
    fail "/status shows $open_rows open rows, expected $open_count"
  for id in $solved_ids; do
    n=$(count "$work/status" "href=\"/results/$id\"")
    [ "$n" -ge 1 ] || fail "/status does not link /results/$id"
  done
  for id in $open_ids; do
    n=$(count "$work/status" "href=\"/results/$id\"")
    [ "$n" = 0 ] || fail "/status links /results/$id, but $id is open"
  done
fi

if [ "$failures" -ne 0 ]; then
  echo "check_site_pages: $failures assertion(s) failed"
  exit 1
fi
echo "check_site_pages: the release serves all $total challenges"
