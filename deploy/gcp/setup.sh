#!/bin/sh
# One-time Google Cloud setup for deploying ecc-challenges.com from CI.
#
# Run this once, by hand, from a shell whose gcloud is authenticated as someone
# who may create service accounts and grant IAM roles in the project. It is
# idempotent: every step is skipped if the object already exists, so it is safe
# to re-run after a partial failure or to confirm the state.
#
#   ./setup.sh --project PROJECT_ID --repo isogeny-labs/ecc-challenges \
#     --vm ecc-challenges --zone us-east1-b [--region us-east1] [--apply]
#
# Without --apply it only prints what it would do.
#
# What it creates:
#   * an Artifact Registry Docker repository for the web and audit images;
#   * a deploy service account, with no key, that CI impersonates;
#   * a Workload Identity Pool and an OIDC provider trusting GitHub Actions,
#     restricted to this repository AND to pushes of refs/heads/main;
#   * the IAM bindings the deploy needs, and nothing wider.
#
# No key is ever downloaded. CI authenticates with a short-lived token minted
# from its GitHub OIDC identity, so there is no credential in the repository,
# in GitHub secrets, or on an operator's laptop to leak or rotate.
set -eu

project=
repo=
vm=
zone=
region=
ar_repo=ecc-challenges
pool=github
provider=ecc-challenges
sa=ecc-deploy
apply=no

usage() {
  cat >&2 <<'EOF'
usage: setup.sh --project PROJECT_ID --repo OWNER/NAME --vm NAME --zone ZONE
                [--region REGION] [--ar-repo NAME] [--pool NAME]
                [--provider NAME] [--service-account NAME] [--apply]
EOF
  exit 2
}

while [ $# -gt 0 ]; do
  case $1 in
    --project) project=${2?}; shift 2 ;;
    --repo) repo=${2?}; shift 2 ;;
    --vm) vm=${2?}; shift 2 ;;
    --zone) zone=${2?}; shift 2 ;;
    --region) region=${2?}; shift 2 ;;
    --ar-repo) ar_repo=${2?}; shift 2 ;;
    --pool) pool=${2?}; shift 2 ;;
    --provider) provider=${2?}; shift 2 ;;
    --service-account) sa=${2?}; shift 2 ;;
    --apply) apply=yes; shift ;;
    -h|--help) usage ;;
    *) echo "setup.sh: unknown argument $1" >&2; usage ;;
  esac
done

[ -n "$project" ] || { echo "setup.sh: --project is required" >&2; usage; }
[ -n "$repo" ] || { echo "setup.sh: --repo is required" >&2; usage; }
[ -n "$vm" ] || { echo "setup.sh: --vm is required" >&2; usage; }
[ -n "$zone" ] || { echo "setup.sh: --zone is required" >&2; usage; }
case $repo in */*) ;; *) echo "setup.sh: --repo must be OWNER/NAME" >&2; exit 2 ;; esac
if [ -z "$region" ]; then region=$(echo "$zone" | sed 's/-[a-z]$//'); fi

command -v gcloud >/dev/null || { echo "setup.sh: gcloud is not installed" >&2; exit 1; }

# Refuse to act on a project other than the one named, whatever gcloud's
# ambient configuration says: a deploy identity created in the wrong project is
# a quiet, confusing failure later.
number=$(gcloud projects describe "$project" --format='value(projectNumber)')
[ -n "$number" ] || { echo "setup.sh: cannot read project $project" >&2; exit 1; }
sa_email="$sa@$project.iam.gserviceaccount.com"
principal="principalSet://iam.googleapis.com/projects/$number/locations/global/workloadIdentityPools/$pool/attribute.repository/$repo"

run() {
  if [ "$apply" = yes ]; then
    echo "+ $*"
    "$@"
  else
    echo "would run: $*"
  fi
}

# `gcloud ... describe` is the existence test; its stderr is noise when the
# object is simply absent, which is the normal first-run case.
exists() { "$@" >/dev/null 2>&1; }

echo "project $project ($number), region $region, zone $zone, repo $repo"
echo

echo "== APIs =="
run gcloud services enable \
  artifactregistry.googleapis.com iamcredentials.googleapis.com \
  sts.googleapis.com iap.googleapis.com oslogin.googleapis.com \
  compute.googleapis.com --project "$project"

echo "== Artifact Registry =="
if exists gcloud artifacts repositories describe "$ar_repo" --location "$region" --project "$project"; then
  echo "repository $ar_repo already exists in $region"
else
  run gcloud artifacts repositories create "$ar_repo" \
    --repository-format=docker --location "$region" --project "$project" \
    --description="ecc-challenges.com web and audit images"
fi

echo "== Deploy service account =="
if exists gcloud iam service-accounts describe "$sa_email" --project "$project"; then
  echo "service account $sa_email already exists"
else
  run gcloud iam service-accounts create "$sa" --project "$project" \
    --display-name="ecc-challenges CI deploy" \
    --description="Impersonated by GitHub Actions through Workload Identity Federation. No keys."
fi

echo "== Workload Identity Pool and provider =="
if exists gcloud iam workload-identity-pools describe "$pool" --location global --project "$project"; then
  echo "pool $pool already exists"
else
  run gcloud iam workload-identity-pools create "$pool" --location global \
    --project "$project" --display-name="GitHub Actions"
fi

# attribute-condition is the real gate. Without it every GitHub repository in
# the world can mint a token for this pool; `assertion.repository` is set by
# GitHub, not by the workflow, so it cannot be forged by a fork or a PR.
if exists gcloud iam workload-identity-pools providers describe "$provider" \
     --workload-identity-pool "$pool" --location global --project "$project"; then
  echo "provider $provider already exists (check its attribute-condition by hand if it predates this script)"
else
  run gcloud iam workload-identity-pools providers create-oidc "$provider" \
    --workload-identity-pool "$pool" --location global --project "$project" \
    --display-name="ecc-challenges deploys" \
    --issuer-uri="https://token.actions.githubusercontent.com" \
    --attribute-mapping="google.subject=assertion.sub,attribute.repository=assertion.repository,attribute.ref=assertion.ref" \
    --attribute-condition="assertion.repository == '$repo' && assertion.ref == 'refs/heads/main'"
fi

echo "== IAM =="
# Impersonation: only tokens carrying this repository's identity may act as the
# deploy account.
run gcloud iam service-accounts add-iam-policy-binding "$sa_email" \
  --project "$project" --role=roles/iam.workloadIdentityUser --member="$principal"

# Push images. writer, not admin: CI may add versions and may not delete the
# repository or change its policy.
run gcloud artifacts repositories add-iam-policy-binding "$ar_repo" \
  --location "$region" --project "$project" \
  --role=roles/artifactregistry.writer --member="serviceAccount:$sa_email"

# Reach the VM. osLogin maps the deploy account to an unprivileged Unix user
# whose sudo is restricted by the sudoers rule in README.md; the IAP binding
# lets it tunnel without the VM holding a public SSH port.
run gcloud compute instances add-iam-policy-binding "$vm" --zone "$zone" \
  --project "$project" --role=roles/compute.osLogin \
  --member="serviceAccount:$sa_email"
run gcloud compute instances add-iam-policy-binding "$vm" --zone "$zone" \
  --project "$project" --role=roles/iap.tunnelResourceAccessor \
  --member="serviceAccount:$sa_email"

cat <<EOF

Set these as GitHub Actions repository variables
(Settings -> Secrets and variables -> Actions -> Variables). None is a secret.

  GCP_PROJECT_ID        $project
  GCP_PROJECT_NUMBER    $number
  GCP_REGION            $region
  GCP_AR_REPOSITORY     $ar_repo
  GCP_WIF_POOL          $pool
  GCP_WIF_PROVIDER      $provider
  GCP_DEPLOY_SA         $sa_email
  GCP_VM_NAME           $vm
  GCP_VM_ZONE           $zone
  ECC_COMPOSE_DIR       /opt/ecc-challenges   (wherever the compose file lives)
  ECC_PUBLIC_ORIGIN     https://ecc-challenges.com

Then make the host-side change in README.md ("Host-side contract") before the
first deploy, and read "First deploy" there: the VM's compose file has to take
its images from \${ECC_WEB_IMAGE} and \${ECC_AUDIT_IMAGE}.
EOF

if [ "$apply" != yes ]; then
  echo
  echo "Nothing was changed. Re-run with --apply."
fi
