#!/bin/sh
# Roll the site's compose stack onto new images, on the Compute Engine host.
#
# This runs ON THE VM, not on the runner: .github/workflows/deploy.yml copies
# it over with `gcloud compute scp` and runs it with sudo. It can also be run
# by hand from an SSH session, which is the documented rollback path:
#
#   sudo ./rollout.sh --dir /opt/ecc-challenges \
#     --web REGION-docker.pkg.dev/PROJECT/REPO/web@sha256:... \
#     --audit REGION-docker.pkg.dev/PROJECT/REPO/audit@sha256:...
#
# The contract with the compose file is one line per service: it must read its
# image from ${ECC_WEB_IMAGE} and ${ECC_AUDIT_IMAGE}, which this script writes
# into `deploy.env` beside it. See README.md in this directory.
#
# Images are pinned by digest, never by tag, so what CI verified is what the
# host runs and a rollback names an exact earlier build. The digests the stack
# was running are saved first; if the new one does not come up healthy they are
# put back and the stack is restarted on them, so a bad build leaves the site
# on the last good images rather than down.
#
# Database migrations are NOT run here. Schema changes are explicit, applied by
# an operator before the deploy that needs them (docs/operations.md).
set -eu

dir=/opt/ecc-challenges
web=
audit=
compose_file=
timeout=120
service_web=web
service_audit=audit

usage() {
  echo "usage: rollout.sh --dir DIR --web IMAGE --audit IMAGE [--file FILE]" >&2
  echo "                  [--timeout SECONDS] [--web-service NAME] [--audit-service NAME]" >&2
  exit 2
}

while [ $# -gt 0 ]; do
  case $1 in
    --dir) dir=${2?missing value for --dir}; shift 2 ;;
    --web) web=${2?missing value for --web}; shift 2 ;;
    --audit) audit=${2?missing value for --audit}; shift 2 ;;
    --file) compose_file=${2?missing value for --file}; shift 2 ;;
    --timeout) timeout=${2?missing value for --timeout}; shift 2 ;;
    --web-service) service_web=${2?missing value for --web-service}; shift 2 ;;
    --audit-service) service_audit=${2?missing value for --audit-service}; shift 2 ;;
    -h|--help) usage ;;
    *) echo "rollout.sh: unknown argument $1" >&2; usage ;;
  esac
done

[ -n "$web" ] || { echo "rollout.sh: --web is required" >&2; usage; }
[ -n "$audit" ] || { echo "rollout.sh: --audit is required" >&2; usage; }
case $web in *@sha256:*) ;; *) echo "rollout.sh: --web must be pinned by digest, got $web" >&2; exit 2 ;; esac
case $audit in *@sha256:*) ;; *) echo "rollout.sh: --audit must be pinned by digest, got $audit" >&2; exit 2 ;; esac
[ -d "$dir" ] || { echo "rollout.sh: $dir does not exist on this host" >&2; exit 1; }

cd "$dir"

if [ -n "$compose_file" ]; then
  set -- -f "$compose_file"
elif [ -f compose.yaml ]; then
  set -- -f compose.yaml
elif [ -f docker-compose.yml ]; then
  set -- -f docker-compose.yml
else
  echo "rollout.sh: no compose.yaml or docker-compose.yml in $dir; pass --file" >&2
  exit 1
fi

compose() { docker compose "$@"; }
env_file=$dir/deploy.env

# The compose file must take its images from these two variables. Without that
# the pull below would fetch nothing and `up` would silently keep the old
# containers: a deploy that reports success and changes nothing is worse than
# one that fails, so stop here instead.
for want in ECC_WEB_IMAGE ECC_AUDIT_IMAGE; do
  if ! grep -q "$want" "$2"; then
    echo "rollout.sh: $2 never mentions \${$want}." >&2
    echo "  The compose file must read its images from ECC_WEB_IMAGE and" >&2
    echo "  ECC_AUDIT_IMAGE; see deploy/gcp/README.md, 'Host-side contract'." >&2
    exit 1
  fi
done

# What is running now, by digest, so a failed rollout can be undone exactly.
previous_web=
previous_audit=
if [ -f "$env_file" ]; then
  previous_web=$(sed -n 's/^ECC_WEB_IMAGE=//p' "$env_file" | tail -n 1)
  previous_audit=$(sed -n 's/^ECC_AUDIT_IMAGE=//p' "$env_file" | tail -n 1)
fi
# Only deploy.env records a rollback target. `docker compose images` reports
# local image IDs, which are not pullable references, so there is no second
# source: the first rollout on a host simply has nothing to go back to.

echo "rollout: $dir"
echo "  from web:   ${previous_web:-unknown}"
echo "  to   web:   $web"
echo "  from audit: ${previous_audit:-unknown}"
echo "  to   audit: $audit"

write_env() {
  umask 022
  tmp=$env_file.$$
  cat > "$tmp" <<EOF
# Written by deploy/gcp/rollout.sh. Edit the deploy, not this file.
ECC_WEB_IMAGE=$1
ECC_AUDIT_IMAGE=$2
EOF
  mv "$tmp" "$env_file"
}

# Healthy means the web container answers its own /health, which opens a
# database connection. Checked inside the container, so a wedged Caddy or a
# firewall cannot make a broken app look fine; the workflow checks the public
# origin separately afterwards.
healthy() {
  waited=0
  while [ "$waited" -lt "$timeout" ]; do
    if compose "$@" exec -T "$service_web" python -c '
import sys, urllib.request
try:
    with urllib.request.urlopen("http://127.0.0.1:8080/health", timeout=5) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
' >/dev/null 2>&1; then
      echo "rollout: web is healthy after ${waited}s"
      return 0
    fi
    sleep 5
    waited=$((waited + 5))
  done
  echo "rollout: web did not answer /health within ${timeout}s" >&2
  return 1
}

write_env "$web" "$audit"

if ! compose "$@" pull "$service_web" "$service_audit"; then
  echo "rollout: pull failed; nothing was restarted" >&2
  if [ -n "$previous_web" ] && [ -n "$previous_audit" ]; then
    write_env "$previous_web" "$previous_audit"
  fi
  exit 1
fi

if compose "$@" up -d --remove-orphans && healthy "$@"; then
  echo "rollout: done"
  compose "$@" ps
  exit 0
fi

echo "rollout: FAILED; restoring the previous images" >&2
if [ -n "$previous_web" ] && [ -n "$previous_audit" ]; then
  write_env "$previous_web" "$previous_audit"
  if compose "$@" up -d && healthy "$@"; then
    echo "rollout: rolled back to $previous_web" >&2
    exit 1
  fi
  echo "rollout: ROLLBACK ALSO FAILED; the site needs an operator now" >&2
  exit 1
fi
echo "rollout: no previous digest recorded, so there is nothing to roll back to." >&2
echo "  Pick an earlier digest from Artifact Registry and re-run this script." >&2
exit 1
