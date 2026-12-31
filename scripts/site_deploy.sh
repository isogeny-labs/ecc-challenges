#!/usr/bin/env bash
# Apply a site release on the single-host deployment.
#
# The deploy workflow (/.github/workflows/deploy.yml) builds the web and audit
# images from a main commit, uploads them to gs://ecc-site-deploy/<sha>/ and
# runs this script over IAP SSH. It loads the images, points the compose stack
# at them, restarts the app services, and checks /health. The previous images
# stay tagged as :rollback for one manual `docker tag` recovery.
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

gsutil -q cp "$BUCKET/$SHA/web.tar.gz" "$BUCKET/$SHA/audit.tar.gz" "$WORK/"

for img in web audit; do
  sudo docker load -q -i "$WORK/$img.tar.gz"
  sudo docker tag "ecc-challenges-$img:$SHA" "ecc-challenges-$img:deploy-candidate"
done

# Keep the running images as the rollback target, then promote the candidate.
for img in web audit; do
  sudo docker tag "ecc-challenges-$img:deploy" "ecc-challenges-$img:rollback" 2>/dev/null || true
  sudo docker tag "ecc-challenges-$img:deploy-candidate" "ecc-challenges-$img:deploy"
done

cd "$DEPLOY"
sudo docker compose up -d web audit index reconcile
sudo docker compose up -d init || true   # migrations; idempotent

for attempt in $(seq 1 30); do
  code=$(curl -s -o /dev/null -w "%{http_code}" --max-time 5 http://localhost/health || true)
  if [ "$code" = "200" ]; then
    echo "[$(date -Is)] deploy $SHA healthy"
    rm -rf "$WORK"   # the bucket's 7-day lifecycle rule clears the archives
    exit 0
  fi
  sleep 10
done

echo "[$(date -Is)] deploy $SHA FAILED health check; rolling back"
for img in web audit; do
  sudo docker tag "ecc-challenges-$img:rollback" "ecc-challenges-$img:deploy"
done
sudo docker compose up -d web audit index reconcile
exit 1
