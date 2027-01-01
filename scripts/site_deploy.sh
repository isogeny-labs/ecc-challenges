#!/usr/bin/env bash
# Apply a site release on the single-host deployment.
#
# The deploy workflow (/.github/workflows/deploy.yml) packs the main commit
# into gs://ecc-site-deploy/<sha>/src.tar.gz and runs this script over IAP
# SSH. It builds the web and audit images here -- throttled, because these
# CPUs also serve the site -- keeps the running images tagged :rollback,
# promotes the build, restarts the app services, waits for /health and then
# checks that the release actually serves the catalogue, rolling back on
# either failure. Dependency and verifier layers come from the docker cache,
# so a merge-to-main build only redoes the source layer.
#
# /health is {"ok":true} and nothing more, so it catches a broken boot and
# nothing else: a build that starts and serves the wrong pages used to be
# promoted silently. scripts/check_site_pages.sh, run below against the live
# origin once the host reports healthy, compares the public catalogue pages
# with this release's own challenge list, and a failure there takes the same
# rollback as a failed health check.
#
# Usage (on the VM, as eccadmin): site_deploy.sh <commit-sha>
set -euo pipefail

SHA="${1:?usage: site_deploy.sh <commit-sha>}"
BUCKET=gs://ecc-site-deploy
WORK=/home/eccadmin/site-releases/$SHA
DEPLOY=/home/eccadmin/ecc-challenges-deploy
LOG=/home/eccadmin/site-releases/deploy.log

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
sudo docker compose up -d web audit index reconcile
sudo docker compose up -d init || true   # migrations; idempotent

roll_back() {   # the one rollback path: both failures below take it
  echo "[$(date -Is)] deploy $SHA FAILED: $1; web logs follow"
  sudo docker logs --tail 30 ecc-challenges-web-1 2>&1 || true
  echo "[$(date -Is)] rolling back"
  for img in web audit; do
    sudo docker tag "ecc-challenges-$img:rollback" "ecc-challenges-$img:deploy"
  done
  sudo docker compose up -d web audit index reconcile
  exit 1
}

healthy=no
for attempt in $(seq 1 60); do
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 \
    --resolve ecc-challenges.com:443:127.0.0.1 https://ecc-challenges.com/health || true)
  if [ "$code" = "200" ]; then
    healthy=yes
    break
  fi
  sleep 10
done
[ "$healthy" = yes ] || roll_back "health check"

echo "[$(date -Is)] deploy $SHA healthy; checking the public catalogue"
# Three attempts: the first request after a restart can time out while the
# page caches fill, and an unnecessary rollback is worse than half a minute.
# A release that is still wrong on the third attempt is rolled back.
served=no
for attempt in 1 2 3; do
  if bash "$WORK/src/scripts/check_site_pages.sh" \
       --source "$WORK/src" \
       --origin https://ecc-challenges.com \
       --resolve ecc-challenges.com:443:127.0.0.1; then
    served=yes
    break
  fi
  echo "[$(date -Is)] catalogue check attempt $attempt failed"
  sleep 10
done
[ "$served" = yes ] || roll_back "catalogue check"

echo "[$(date -Is)] deploy $SHA healthy and serving the catalogue"
rm -rf "$WORK"   # the bucket's 7-day lifecycle rule clears the source archive
exit 0
