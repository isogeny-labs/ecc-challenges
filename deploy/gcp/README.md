# Deploying ecc-challenges.com

The public site is a `docker compose` stack on a Compute Engine VM: Caddy
terminates TLS on the instance's address and proxies to the `web` container
(uvicorn), with `audit` alongside it. `.github/workflows/deploy.yml` deploys it
on every push to `main`.

Before this existed, deploying was a manual step somebody had to remember, and
the live site drifted days behind `main`: on 2026-12-31 it was serving a build
from between 24 and 29 December, with six merged pull requests (#116, #117,
#118, #121, #123, #124) not serving. That is the failure this closes.

`docs/operations.md` describes an AWS/ECS deployment that the site does not
use. It is kept for the queue, archive and campaign operations it also covers;
for anything about *where the site runs and how a release reaches it*, this
file is the current one.

## How a deploy runs

1. A commit lands on `main`.
2. The workflow builds `Dockerfile.web` and `Dockerfile.audit` from that exact
   commit and pushes both to Artifact Registry, tagged with the commit SHA and
   `main`.
3. It resolves each tag to a **digest**. Everything downstream uses the digest,
   so what gets deployed cannot drift from what was built.
4. It copies `rollout.sh` to the VM and runs it there: the digests go into
   `deploy.env`, then `docker compose pull` and `up -d`.
5. `rollout.sh` polls `/health` **inside** the web container until it answers
   200. If it does not, the previous digests are restored and the stack is
   brought back up on them.
6. The workflow then checks `https://ecc-challenges.com/health` from outside.

A failure at step 5 leaves the site on the last good build. A failure at step 6
means the containers are healthy but the public origin is not reachable, which
points at Caddy, DNS or the firewall rather than at the new images.

Database migrations are **not** run by any of this. Schema changes stay
explicit: apply them before the deploy that needs them.

## One-time setup

### 1. Google Cloud

Run `setup.sh` from a shell whose `gcloud` is authenticated as someone who can
create service accounts and grant IAM roles. It is idempotent and prints what
it would do unless given `--apply`.

```sh
./setup.sh --project PROJECT_ID --repo isogeny-labs/ecc-challenges \
  --vm VM_NAME --zone VM_ZONE
./setup.sh --project PROJECT_ID --repo isogeny-labs/ecc-challenges \
  --vm VM_NAME --zone VM_ZONE --apply
```

It creates the Artifact Registry repository, a keyless deploy service account,
and a Workload Identity Pool whose OIDC provider accepts **only** this
repository on **only** `refs/heads/main`. `assertion.repository` and
`assertion.ref` are set by GitHub, not by the workflow, so a fork or a pull
request cannot mint a token that the provider will accept.

No service-account key is created or downloaded. There is nothing to rotate and
nothing to leak.

### 2. GitHub repository variables

`setup.sh` prints the list at the end. Set them under Settings → Secrets and
variables → Actions → **Variables**. None of them is a secret:

| Variable | What it is |
| --- | --- |
| `GCP_PROJECT_ID` | project that owns the VM and the registry |
| `GCP_PROJECT_NUMBER` | numeric project id, used in the WIF audience |
| `GCP_REGION` | Artifact Registry region, e.g. `us-east1` |
| `GCP_AR_REPOSITORY` | registry repository name (default `ecc-challenges`) |
| `GCP_WIF_POOL` | pool name (default `github`) |
| `GCP_WIF_PROVIDER` | provider name (default `ecc-challenges`) |
| `GCP_DEPLOY_SA` | deploy service account email |
| `GCP_VM_NAME` | the instance serving the site |
| `GCP_VM_ZONE` | its zone |
| `ECC_COMPOSE_DIR` | directory holding the compose file (default `/opt/ecc-challenges`) |
| `ECC_PUBLIC_ORIGIN` | origin to verify (default `https://ecc-challenges.com`) |

The workflow fails on its first step, before touching Google, if a required one
is unset.

### 3. Runner

The deploy job runs on the self-hosted fleet, like every other job in this
repository (owner decision, 2026-12-20: no job runs on a GitHub-hosted runner).
It targets `wrx90` unless the repository-wide `RUNS_ON` variable redirects it,
the same selector the other workflows use. That runner needs the **Google
Cloud CLI** and **Docker**. The first step
checks for both and fails with this note if either is missing.

### 4. Host-side contract

Two changes on the VM, once.

**The compose file must take its images from variables.** `rollout.sh` writes
`deploy.env` next to the compose file and refuses to run if the compose file
never mentions them — a deploy that silently keeps the old containers is worse
than one that fails:

```yaml
services:
  web:
    image: ${ECC_WEB_IMAGE}
    env_file: [deploy.env]
  audit:
    image: ${ECC_AUDIT_IMAGE}
    env_file: [deploy.env]
```

Compose reads `deploy.env` for the substitution if it is also named in
`--env-file`, or if it is the `.env` file in the project directory; the
simplest arrangement is a symlink:

```sh
ln -s deploy.env /opt/ecc-challenges/.env
```

**The deploy account needs to run the rollout.** Its OS Login user must be able
to run that one script, and pull from Artifact Registry:

```sh
gcloud auth configure-docker REGION-docker.pkg.dev   # on the VM, once
echo 'sa_ecc-deploy ALL=(root) NOPASSWD: /bin/sh /tmp/ecc-rollout.sh *' \
  | sudo tee /etc/sudoers.d/ecc-deploy
```

Check the OS Login user name with `gcloud compute os-login describe-profile`
while authenticated as the deploy account; it is derived from the account, not
chosen.

### 5. First deploy

Run the workflow by hand first (Actions → Deploy the site → Run workflow) so
the first one is watched rather than discovered. The VM has no recorded
previous digest until a deploy has run, so the first rollout has nothing to
roll back to — if it fails, use the manual path below.

## Rolling back

Preferred, and what a revert is for: revert the commit on `main`. The merge
deploys the reverted tree the same way every other merge deploys.

When the site is down and that is too slow, run the rollout by hand with an
earlier digest. Any digest in the registry is deployable:

```sh
gcloud artifacts docker images list \
  REGION-docker.pkg.dev/PROJECT/ecc-challenges/web \
  --include-tags --sort-by=~UPDATE_TIME --limit=10
```

```sh
gcloud compute ssh VM_NAME --zone VM_ZONE --tunnel-through-iap
```

```sh
sudo /bin/sh /tmp/ecc-rollout.sh --dir /opt/ecc-challenges \
  --web REGION-docker.pkg.dev/PROJECT/ecc-challenges/web@sha256:OLD \
  --audit REGION-docker.pkg.dev/PROJECT/ecc-challenges/audit@sha256:OLD
```

`cat /opt/ecc-challenges/deploy.env` shows what is deployed right now.

## Checking what is live

`/health` only says the app can reach its database; it does not say which build
is serving. To confirm a specific change is live, ask for something only that
build has — a route that did not exist before, or changed page text:

```sh
curl -sS -o /dev/null -w '%{http_code}\n' https://ecc-challenges.com/algorithms
```

## What is still manual

* **DNS.** `www.ecc-challenges.com` still resolves to an AWS Global Accelerator
  address left over from the setup `docs/operations.md` describes, and resets
  the connection. Point it at the VM or drop the record.
* **Migrations**, as above.
* **The VM itself** — its creation, its Caddy configuration and its compose
  file are not in this repository. Only the rollout is.
