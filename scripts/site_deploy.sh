#!/usr/bin/env bash
# Apply a site release on the single-host deployment.
#
# The deploy workflow (/.github/workflows/deploy.yml) packs the main commit
# into gs://ecc-site-deploy/<sha>/src.tar.gz and runs this script over IAP
# SSH. It builds the web and audit images here -- throttled, because these
# CPUs also serve the site -- keeps the running images tagged :rollback,
# promotes the build, applies migrations, restarts the app services, and
# polls /health, rolling back on failure. Dependency and verifier layers come
# from the docker cache, so a merge-to-main build only redoes the source layer.
#
# Usage (on the VM, as eccadmin): site_deploy.sh <commit-sha>
set -euo pipefail

SHA="${1:?usage: site_deploy.sh <commit-sha>}"
BUCKET=gs://ecc-site-deploy
# The defaults are the VM's layout. They are overridable only so the
# regression test can drive this script against stubs: the production compose
# file lives on the host, not in this repository, so there is nothing else to
# exercise it with. Nothing in the deploy path sets them.
ECC_DEPLOY_HOME=${ECC_DEPLOY_HOME:-/home/eccadmin}
WORK=$ECC_DEPLOY_HOME/site-releases/$SHA
DEPLOY=${ECC_DEPLOY_DIR:-$ECC_DEPLOY_HOME/ecc-challenges-deploy}
LOG=$ECC_DEPLOY_HOME/site-releases/deploy.log

mkdir -p "$WORK"
exec >> >(tee -a "$LOG") 2>&1
echo "[$(date -Is)] deploy $SHA starting"

gsutil -q cp "$BUCKET/$SHA/src.tar.gz" "$WORK/src.tar.gz"
mkdir -p "$WORK/src"
tar -xzf "$WORK/src.tar.gz" -C "$WORK/src"
find "$WORK/src" -name "._*" -delete

# Throttled: the site stays responsive while the audit image's self-tests run.
BUILD="sudo docker build --cpu-shares=2048 --memory=6g"
$BUILD -t "ecc-challenges-web:$SHA"    -f "$WORK/src/Dockerfile.web"   "$WORK/src"
$BUILD -t "ecc-challenges-audit:$SHA"  -f "$WORK/src/Dockerfile.audit" "$WORK/src"

for img in web audit; do
  sudo docker tag "ecc-challenges-$img:deploy" "ecc-challenges-$img:rollback" 2>/dev/null || true
  sudo docker tag "ecc-challenges-$img:$SHA" "ecc-challenges-$img:deploy"
done

cd "$DEPLOY"

restore_previous_images() {
  for img in web audit; do
    sudo docker tag "ecc-challenges-$img:rollback" "ecc-challenges-$img:deploy" 2>/dev/null || true
  done
}

# Migrations first, to completion, and a failure stops the deploy.
#
# This was `up -d init || true`, which could not fail for two separate
# reasons: `|| true` discarded the status, and `up -d` returns once the
# container has *started*, so the migration's own exit code was never read
# even without it. It also ran after the app had been restarted. A migration
# that failed was therefore invisible, and the new image served against the
# old schema.
#
# `run --rm` waits for the container and propagates its exit status, and
# running it before the app restart means a failure leaves the old code
# serving the old schema -- consistent, if stale -- instead of new code
# serving a schema that was never migrated. The repository's own compose file
# states the same order: `depends_on: init: service_completed_successfully`.
#
# The migrations are idempotent (`sql/*.sql` are written with IF NOT EXISTS),
# so re-running them on the next deploy attempt is safe.
if ! sudo docker compose run --rm init; then
  echo "[$(date -Is)] deploy $SHA FAILED migrations; the app was not restarted"
  restore_previous_images
  exit 1
fi

sudo docker compose up -d web audit index reconcile

for attempt in $(seq 1 60); do
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 \
    --resolve ecc-challenges.com:443:127.0.0.1 https://ecc-challenges.com/health || true)
  if [ "$code" = "200" ]; then
    echo "[$(date -Is)] deploy $SHA healthy"
    rm -rf "$WORK"   # the bucket's 7-day lifecycle rule clears the source archive
    exit 0
  fi
  sleep 10
done

echo "[$(date -Is)] deploy $SHA FAILED health check; web logs follow"
sudo docker logs --tail 30 ecc-challenges-web-1 2>&1 || true
echo "[$(date -Is)] rolling back"
restore_previous_images
sudo docker compose up -d web audit index reconcile
exit 1
