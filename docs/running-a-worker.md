# Running a worker

A worker is one process that walks one curve and uploads distinguished points.
It is the same program everywhere; only the packaging differs. Pick the row
that matches what you have:

| You have | Use | Files |
| --- | --- | --- |
| A Linux box with an NVIDIA GPU and Docker | [Docker](#docker) | command on your dashboard |
| Several workers on one machine | [Docker Compose](#docker-compose) | `deploy/docker/` |
| A Kubernetes cluster (CPU or GPU nodes) | [Kubernetes](#kubernetes) | `deploy/kubernetes/` |
| A server without containers | [Native install + systemd](#native-install-and-systemd) | `deploy/native/`, `deploy/systemd/` |
| A Mac (Apple silicon or Intel), using its GPU through Metal | [macOS](#macos) | `deploy/native/install.sh`, `deploy/launchd/` |
| A Windows PC (x64 or ARM64) | [Windows](#windows) | `deploy/native/install.ps1` |
| Docker, but managed by systemd | [systemd + Docker](#systemd-with-docker) | `deploy/systemd/ecc-worker-docker@.service` |
| Rootless Podman | [Podman Quadlet](#podman) | `deploy/podman/` |
| A university or lab cluster with Slurm | [Apptainer + Slurm](#apptainer-and-slurm) | `deploy/hpc/` |
| No hardware, a cloud GPU account | [Modal](modal-workers.md), RunPod or any container host | `scripts/modal_worker.py` |

The live site lists the enabled curves at
[`/v1/campaigns`](https://ecc-challenges.com/v1/campaigns). The 19 October 2026
release enabled protocol 2 for all 24 curves, and protocol 2 is now the only
worker protocol: the original ECC2K-130 protocol 1 ingest is retired (its
routes answer 410) and its archive is read-only.

## Quickest start

If a coding agent is helping you, use [agent setup](agents.md) and give it
the [worker skill](https://ecc-challenges.com/skill.md). It picks the
machine, installs prerequisites, handles private key entry and persistent
state, and checks worker health. If Docker, Python or build tools are missing,
start with [installing prerequisites](../skills/ecc-challenges-worker/references/prerequisites.md).

On a Mac or a Linux machine without Docker, one command downloads the source,
builds the native worker into `~/.local/ecc-challenges`, asks for your API key
and offers to start the worker:

```sh
curl -fsSL https://ecc-challenges.com/install.sh | sh
```

On Windows, in PowerShell (it installs to `%LOCALAPPDATA%\ecc-challenges`):

```powershell
irm https://ecc-challenges.com/install.ps1 | iex
```

Once installed, the worker is a command. `ecc-worker run` starts it, and a
native install needs nothing else: the state directory defaults to
`~/ecc-data/<challenge>` and the key to `~/.config/ecc-challenges/api-key`.

```sh
~/.local/ecc-challenges/bin/ecc-worker run --campaign eccp-131
~/.local/ecc-challenges/bin/ecc-worker --help
```

The commands are `run`, `check` (test the engine against every curve),
`preflight` (report whether this worker could start), `close` (retire the run in
this state directory) and `devices` (list what the engine can see). Running the
worker with no arguments still starts it, which is what the images' entry point
does.

Options and commands are the interface. Every setting has an option, listed by
`--help`; nothing needs an environment variable. The container, systemd and
Kubernetes recipes below set the matching variables instead, because that is how
those systems pass configuration, and an option wins over a variable when both
are given. [Settings](#settings) maps the two.

The contributor key is deliberately not an option. Pass `--key-file`, or let a
native install find the saved key: anything written in a command line is visible
to other users of the machine through the process list, and is kept in shell
history.

| Option | Variable | Chooses |
| --- | --- | --- |
| `--campaign ID` | `ECC_CAMPAIGN` | The challenge to work on |
| `--state-dir DIR` | `ECC_STATE_DIR` | Where the run ID and checkpoint live |
| `--state-root DIR` | `ECC_STATE_ROOT` | Parent for per-challenge state directories |
| `--key-file PATH` | `ECC_API_KEY_FILE` | The contributor key file |
| `--api-url URL` | `ECC_API_URL` | The gateway to upload to |
| `--backend NAME` | `ECC_BACKEND` | `auto`, `cpu`, `cuda` or `metal` |
| `--gpu N` | `ECC_GPU` | Which GPU, by index |
| `--threads N` | `OMP_NUM_THREADS` | CPU engine threads |
| `--engine PATH` | `ECC_GENERIC_ENGINE` | The engine binary to walk with |
| `--walk NAME`, `--algorithm NAME` | `ECC_WALK` | `v2`, the adding walk, or `negation` |
| `--lanes N` | `ECC_LANES` | Parallel walks per round |
| `--steps-per-round N` | `ECC_STEPS_PER_ROUND` | Steps between checkpoints |
| `--out DIR` (on `check`) | `ECC_CHECK_OUT` | Where `check` writes its receipt |

### Choosing a GPU

`devices` asks the engine what it can see, without starting a round, and prints
the index that `--gpu` takes. Add `--json` for the engine's own output.

```sh
ecc-worker devices
```

```
engine   /home/you/.local/ecc-challenges/bin/generic-engine
backends cpu, cuda
cpu      32 threads  --backend cpu [--threads N]
cuda     2 devices, indexes 0, 1  --backend cuda --gpu N
```

Run one worker per GPU, each with its own state directory, and never share a
state directory between live runs:

```sh
ecc-worker run --campaign eccp-131 --backend cuda --gpu 0 --state-dir ~/ecc-data/gpu0 &
ecc-worker run --campaign eccp-131 --backend cuda --gpu 1 --state-dir ~/ecc-data/gpu1 &
```

On a Mac the Metal devices are listed by name, and `--gpu` indexes that list.
`--gpu` applies to the GPU backends; the CPU backend takes `--threads` instead.

`--lanes` and `--steps-per-round` are fixed for a run once it starts, so a state
directory that already holds a run keeps the values it began with. A mistyped
number is refused before any work begins, with exit code 10.

Both installers read `ECC_CAMPAIGN` (default `eccp-131`) from the environment, for
example `curl -fsSL https://ecc-challenges.com/install.sh | ECC_CAMPAIGN=ecc2-131 sh`,
and print the command that starts the worker again. They also read
`ECC_API_KEY`: when it is set the installer validates the key, saves it to the
key file (replacing a stale one) and removes it from the environment before
the worker starts, so no prompt is needed. The dashboard shows such a
copy-ready command, with the key filled in, right after it creates a key. A
key file that does not have the shape of a key is replaced after a prompt
instead of being handed to the worker. They wrap the
`deploy/native` installers described below; the scripts are in
`src/ecc_challenges/install/`. Run the same command to update.

## Before you start

1. Sign in at [ecc-challenges.com](https://ecc-challenges.com) and create an
   API key. The default scope, *worker*, is all a worker needs; it cannot
   create or revoke keys, so a key copied from the machine does no more than
   run workers. Save it where only you can read it:

   ```sh
   mkdir -p ~/.config/ecc-challenges
   (umask 077; cat > ~/.config/ecc-challenges/api-key)   # paste, then Ctrl-D
   ```

   Once a key exists, the `ecc` command can create and revoke keys, list runs
   and change the leaderboard listing from a terminal; see
   [command line](cli.md).

2. Pick a curve from the catalog, for example `eccp-131` or `ecc2-131`.

3. Know the rules every recipe follows:
   - One state directory per worker, kept for the life of the run. The worker
     stores its run ID and checkpoint there and locks it. Do not share it
     between workers. Do not wipe it while the run is active, or the work since
     the last upload is lost.
   - At most 8 active runs per account. Additional keys share this limit.
     Closing a run releases an active slot; the lifetime run limit still applies.
   - Stop with SIGTERM and allow up to two minutes. The worker finishes the
     current round, uploads what it has and saves. Every recipe here is set up
     that way.
   - To retire a generic protocol 2 worker, let it flush pending uploads, then
     run it once with `ECC_ACTION=close`. This closes the run on the server and
     keeps the data directory as a record. Pausing and resuming does not
     require closing.

## Images

| Image | For | Architectures |
| --- | --- | --- |
| `ecc-challenges-worker` | All 24 curves on CPU or NVIDIA GPUs (Turing through Blackwell) | amd64 |
| `ecc-challenges-worker-cpu` | Smaller CPU-only build of the same generic 24-curve worker | amd64, arm64 |

Images are published to ECR Public under `public.ecr.aws/o1a3z1g6/`; that is
the registry the dashboard and [`/v1/campaigns`](https://ecc-challenges.com/v1/campaigns)
name. Both are also on GitHub Packages under `ghcr.io/aburan28/`, which avoids
ECR Public's anonymous pull allowance; use a digest from the registry you pull
from.
The combined image includes the CUDA engine and a parallel CPU engine, so its
pinned digest works on an amd64 machine with or without a GPU. The CPU-only
image is smaller and also runs on arm64. Use the digest shown on your dashboard
and pin it for anything long-running, so a new release does not change the
code under a run.

The CPU engine in new combined builds uses every core it is given. Run one
worker per machine on CPUs and set `OMP_NUM_THREADS` to limit threads. On
GPUs, run one worker per card.

### Hardware coverage

Every implemented backend handles all 24 pinned Certicom instances, including
prime and binary fields through 359 bits. Acceleration depends on the backend
and host:

| Host | Worker |
| --- | --- |
| Linux x86-64 CPU | Combined image or CPU-only image |
| Linux arm64 CPU, including Graviton | CPU-only image |
| Linux x86-64 NVIDIA GPU, Turing through Blackwell | Combined image with CUDA and a compatible host driver |
| macOS GPU, Apple silicon or Intel Mac with Metal | Native worker; Docker's Linux VM does not expose Metal |
| Linux AMD or Intel GPU | CPU image uses the host CPU; no ROCm, OpenCL or SYCL backend is implemented |
| FPGA instance | CPU image can use its host CPU; FPGA acceleration is not implemented |

The all-curve CUDA image requires a host driver that supports CUDA 13 (Linux
R580 or newer). Its CUDA 13.0 engine includes native code for the supported GPU
generations and uses [CUDA minor-version compatibility](https://docs.nvidia.com/deploy/cuda-compatibility/minor-version-compatibility.html).
The NVIDIA driver requirement check stays enabled.

An FPGA backend needs a board-specific kernel or bitstream and a host runtime.
Mounting an FPGA into a container does not provide the curve arithmetic.
The Docker images target Linux; native Windows and macOS workers use the same
arithmetic core. A supported backend does not enable a campaign at the gateway,
so check the live catalog before starting a worker that uploads.

### Check a new image on your hardware

New builds include a finite offline check for all 24 curves. It needs no API
key and does not register a run or alter a checkpoint. It compares lane states
and distinguished points against the Python reference and tests invalid-input
rejection. Each backend runs 168 checks. A GPU check runs on both the CPU and
the requested GPU backend; it fails if the requested backend is unavailable.

```sh
# Use the image you built or a release that includes --check.
docker run --rm --network none -e ECC_BACKEND=cpu "$ECC_WORKER_IMAGE" --check
docker run --rm --network none --gpus all -e ECC_BACKEND=cuda "$ECC_WORKER_IMAGE" --check
```

Set `ECC_CHECK_OUT` to a new directory in a mounted writable volume to keep
the inputs, outputs and a receipt that binds the results to each engine's
SHA-256. Without it, the temporary artifacts are removed. These are bounded
correctness checks, not throughput measurements or challenge solutions.
CI checks both final images and runs the CPU image natively on amd64 and arm64.
The publishing workflow requires the CPU checks and verifies that anonymous
users can retrieve the published manifests.

### Check that a worker can enroll

`--check` proves the engine computes the right points offline. `--preflight`
proves the other half: that this container, with this key and these settings,
would enroll at the gateway. It runs every startup check a worker makes before
its first walk step and then stops. It registers no run, writes no worker
state and starts no engine, so it is safe to run against the live gateway and
beside a worker that is already running.

```sh
docker run --rm -v ecc-state:/data -v /run/secrets:/run/secrets:ro \
  "$ECC_WORKER_IMAGE" --preflight
```

It prints one JSON object and exits 0 when the worker would enroll. Otherwise
it exits with the code for the failing class, so a fleet can be triaged from
exit status alone, without collecting logs:

| Exit | Status | Meaning |
| --- | --- | --- |
| 0 | `ok` | The worker would enroll |
| 10 | `configuration_invalid` | `ECC_PROTOCOL`, `ECC_ACTION`, `ECC_WALK`, `ECC_LANES` or `ECC_STEPS_PER_ROUND` is not a value the worker accepts |
| 11 | `key_missing` | Neither `ECC_API_KEY` nor the key file could be read. A secret mounted for root is unreadable to the image's `10001` user |
| 12 | `key_malformed` | The key is not a contributor key, or was supplied by file *and* environment |
| 13 | `gateway_url_invalid` | `ECC_API_URL` is unset, is not an HTTPS origin, or redirects somewhere else |
| 20 | `gateway_unreachable` | DNS, TCP, TLS or timeout: the provider's egress rules usually explain this one |
| 21 | `gateway_error` | The gateway answered, with a server error |
| 22 | `rate_limited` | The gateway rate-limited this worker; retry later |
| 30 | `key_rejected` | The gateway knows the request and refuses the key: unknown, revoked or disabled |
| 40 | `campaign_unknown` | The gateway does not serve the selected campaign |
| 41 | `campaign_incompatible` | The campaign's walk or record format differs from this image: pull the current one |
| 50 | `state_unusable` | The state directory is unwritable, locked by another worker, holds another protocol, or its run is closed |
| 1 | `internal_error` | Anything else; the message on stderr names it |

Codes group by tens: 1x local configuration, 2x transport, 3x authentication,
4x campaign, 5x local state. An ordinary start reports the same codes, so a
container that dies while enrolling exits with the code its preflight would
have returned and prints `status=<name> exit=<code>` on stderr.

The report names the campaign the worker would actually run, which is not
always the one you meant. A state directory with no saved run and no
`ECC_CAMPAIGN` starts on `eccp-131`, not `ecc2k-130`; see
[Settings](#settings). Check it before committing a fleet to a long run:

```sh
docker run --rm -v ecc-state:/data -v /run/secrets:/run/secrets:ro \
  "$ECC_WORKER_IMAGE" --preflight | python3 -c 'import json,sys; print(json.load(sys.stdin)["selected"]["campaign"])'
```

## Docker

The dashboard shows the exact GPU command, with your image digest. On an amd64
CPU host, use that same digest without `--gpus all` and `ECC_GPU`:

```sh
ECC_WORKER_IMAGE='public.ecr.aws/o1a3z1g6/ecc-challenges-worker@sha256:a347a784935a7713b204335e8316f780a5c3209d64cc372980c1b35bee9f81ba'
mkdir -p "$PWD/ecc-cpu-eccp-131"
docker run -d --restart unless-stopped --name ecc-cpu-eccp-131 \
  --user "$(id -u):$(id -g)" --stop-timeout 120 \
  -e ECC_BACKEND=cpu -e ECC_PROTOCOL=2 -e ECC_CAMPAIGN=eccp-131 \
  -v "$HOME/.config/ecc-challenges/api-key:/run/secrets/ecc_api_key:ro" \
  -v "$PWD/ecc-cpu-eccp-131:/data" \
  "$ECC_WORKER_IMAGE"
docker logs -f ecc-cpu-eccp-131
```

The worker runs in the background; Ctrl-C stops following its logs. Pause with
`docker stop ecc-cpu-eccp-131` and resume with `docker start ecc-cpu-eccp-131`,
keeping the same container and state directory. If the name already exists, run
`docker start` instead of repeating `docker run`. These match the dashboard's
names. CPU workers use container and directory `ecc-cpu-<challenge>`. GPU
workers use container `ecc-gpu-<challenge>-<GPU_ID>` and directory
`ecc-data-<challenge>-<GPU_ID>`. If you started from an earlier version of this guide, keep the
`ecc-eccp-131` container and `ecc-data-eccp-131` directory it created: a new
directory registers a new run.

The digest above supports all 24 curves on CPU and CUDA and includes the OpenMP
CPU engine. For the CPU-only image, including arm64, use
`public.ecr.aws/o1a3z1g6/ecc-challenges-worker-cpu@sha256:36b39c08cf882efe08e19fd859604a8dceff70998045b8a32c008797c5d16eb0`.
The dashboard shows the current pinned images.

## Docker Compose

`deploy/docker/compose.yaml` runs CPU and GPU workers from the
`ECC_WORKER_IMAGE` digest in `.env`, with a read-only root filesystem, no
capabilities and your own UID, so the key file can stay mode 0600. The
example digest is the amd64 CPU/CUDA image; on an arm64 host set
`ECC_WORKER_IMAGE` to the `ecc-challenges-worker-cpu` digest from your
dashboard. `ECC_CPU_THREADS` in `.env` limits the CPU profile's threads.

```sh
cd deploy/docker
cp example.env .env                      # set ECC_UID/ECC_GID (id -u / id -g), curve, image
install -m 0600 ~/.config/ecc-challenges/api-key api-key
docker compose --profile cpu up -d       # or --profile gpu
docker compose logs -f
```

For more GPUs, copy the `gpu0` service to `gpu1` and change `ECC_GPU`,
`device_ids` and the data directory.

## Kubernetes

Workers run as a StatefulSet, not a Deployment. Each replica gets its own
persistent volume (`data-ecc-worker-cpu-0`, `data-ecc-worker-cpu-1` and so
on), so a rescheduled pod resumes its own run. A Deployment with a shared volume would break the
one-directory-per-worker rule.

```sh
printf '%s' "$(cat ~/.config/ecc-challenges/api-key)" > deploy/kubernetes/base/api-key
kubectl apply -k deploy/kubernetes/cpu      # or deploy/kubernetes/gpu
kubectl -n ecc-challenges logs -f statefulset/ecc-worker-cpu
```

Edit the overlay's patch to change the curve, `replicas` (at most 8 per key) or
the CPU limit. The CPU engine's thread count follows the pod's CPU limit. The
GPU overlay requests `nvidia.com/gpu: 1` per pod and needs the NVIDIA device
plugin or GPU Operator. Pods run as UID 10001 with a read-only root
filesystem, no service-account token and the `RuntimeDefault` seccomp profile.

Scaling down leaves the higher-numbered volumes in place, so scaling back up
resumes those runs. To retire one for good, close its run first (see
[Before you start](#before-you-start)).

## Native install and systemd

For hosts without containers. This needs Python 3.10+, `g++` or `clang++` with
OpenMP, and optionally `nvcc` for a CUDA build.

```sh
git clone https://github.com/isogeny-labs/ecc-challenges && cd ecc-challenges
sudo deploy/native/install.sh
sudo install -m 0600 ~/.config/ecc-challenges/api-key /etc/ecc-challenges/api-key
sudoedit /etc/ecc-challenges/gpu0.env        # curve, backend, GPU index
sudo systemctl enable --now ecc-worker@gpu0
journalctl -fu ecc-worker@gpu0
```

The installer builds the engine on your machine, runs its self-test, puts
everything under `/opt/ecc-challenges` and adds the `ecc-worker@.service`
template. Each instance (`gpu0`, `gpu1`, `cpu`, …) reads
`/etc/ecc-challenges/<instance>.env` and keeps state in
`/var/lib/ecc-challenges/<instance>`. The key stays root-only; systemd passes
the service a private copy. Without root, use
`deploy/native/install.sh --prefix ~/.local/ecc-challenges --no-systemd` and run
`~/.local/ecc-challenges/bin/ecc-worker run` yourself.

## macOS

Apple silicon and Intel Macs run the native worker. The engine is built with
both a CPU backend and a Metal backend, and `ECC_BACKEND=auto` picks Metal
when the engine sees a Metal device. This needs the Xcode command line tools
(`xcode-select --install`) and Python 3.10+ from python.org or Homebrew; the
`/usr/bin/python3` that ships with macOS can be older. When the default
`python3` is too old, the installers use the first newer interpreter named
`python3.14` to `python3.10` on `PATH`, so install Python 3.10+ before running
them or set `PYTHON` to the interpreter you want.

```sh
git clone https://github.com/isogeny-labs/ecc-challenges && cd ecc-challenges
deploy/native/install.sh --prefix "$HOME/.local/ecc-challenges"
"$HOME/.local/ecc-challenges/bin/ecc-worker" run --campaign eccp-131
```

To choose an interpreter explicitly, including one that Homebrew installed but
did not link as `python3`:

```sh
PYTHON="$(brew --prefix python)/bin/python3" \
  deploy/native/install.sh --prefix "$HOME/.local/ecc-challenges"
```

The installer prints the engine's `--probe` report, which lists the Metal
devices it found. It also writes a launchd agent to
`~/.local/ecc-challenges/com.ecc-challenges.worker.plist`; edit the curve and
state directory, copy it to `~/Library/LaunchAgents/` and load it with
`launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.ecc-challenges.worker.plist`.
`launchctl bootout` sends SIGTERM and allows 150 seconds for the worker to save.
On a Mac with several GPUs, `ECC_GPU` is an index into the probe's
`metal_devices` list. The Metal kernel is compiled from the same source as
the CPU and CUDA engines and must match the CPU backend bit for bit on all 24
curves before it is trusted (see [How each recipe was checked](#how-each-recipe-was-checked)).
For a universal (`arm64;x86_64`) engine or Homebrew's OpenMP, build with
`cmake -S worker -B build` instead.

## Windows

Windows 10 and 11 on x64 or ARM64 run the native worker with the CPU backend,
and with CUDA when the CUDA toolkit is installed (x64). This needs Python 3.10+
from python.org and Visual Studio 2022 or its Build Tools with the "Desktop
development with C++" workload (which includes CMake). In PowerShell:

```powershell
git clone https://github.com/isogeny-labs/ecc-challenges; cd ecc-challenges
powershell -ExecutionPolicy Bypass -File deploy\native\install.ps1
mkdir $env:USERPROFILE\.config\ecc-challenges
notepad $env:USERPROFILE\.config\ecc-challenges\api-key    # paste the key, save
icacls $env:USERPROFILE\.config\ecc-challenges\api-key /inheritance:r /grant:r "${env:USERNAME}:R"
$env:ECC_CAMPAIGN = 'eccp-131'
$env:ECC_STATE_DIR = "$env:USERPROFILE\ecc-data\eccp-131"
& "$env:LOCALAPPDATA\ecc-challenges\bin\ecc-worker.cmd"
```

Stop it with Ctrl-C. The worker finishes the round, uploads and saves; cmd may
then ask "Terminate batch job?", and either answer is fine. The wrapper defaults
`ECC_API_KEY_FILE` to `%USERPROFILE%\.config\ecc-challenges\api-key`. Each
round's checkpoint is written atomically, so a hard stop (closing the window,
Task Manager, a reboot) loses at most the round in progress.

## systemd with Docker

`deploy/systemd/ecc-worker-docker@.service` wraps `docker run` in a unit, with
the same `/etc/ecc-challenges/<instance>.env` files plus `ECC_IMAGE` and, for a
GPU, `ECC_DOCKER_ARGS=--gpus all`. The container runs as UID 10001, so make
the key readable by that group: `install -m 0640 -g 10001 key /etc/ecc-challenges/api-key`.

## Podman

`deploy/podman/ecc-worker.container` is a
[Quadlet](https://docs.podman.io/en/latest/markdown/podman-systemd.unit.5.html)
unit for rootless Podman. The key is a Podman secret, delivered as an
environment variable that the worker removes before starting the engine.

```sh
podman secret create ecc-api-key ~/.config/ecc-challenges/api-key
mkdir -p ~/.config/containers/systemd
cp deploy/podman/ecc-worker.container ~/.config/containers/systemd/
systemctl --user daemon-reload && systemctl --user start ecc-worker
loginctl enable-linger "$USER"
```

## Apptainer and Slurm

Most HPC clusters run Apptainer (formerly Singularity), not Docker.
`deploy/hpc/ecc-worker.sbatch` runs one worker per Slurm array task:

```sh
apptainer pull ecc-worker.sif docker://ghcr.io/aburan28/ecc-challenges-worker@sha256:<digest>
ECC_CAMPAIGN=eccp-131 sbatch --array=0-3 deploy/hpc/ecc-worker.sbatch
```

Slurm sends SIGTERM two minutes before the time limit, so the worker saves
before the job ends. Each array index keeps its own state directory under
`~/ecc-data`, so resubmitting the same array resumes the same runs. Check your
cluster's policy on long-running jobs and outbound HTTPS first.

## Settings

Each variable below has a command-line option, named in its row, and the option
wins when both are given. Prefer the options; these are for the container,
systemd and Kubernetes recipes, which pass configuration as variables.

| Variable | Default | Meaning |
| --- | --- | --- |
| `ECC_CAMPAIGN` | set by the installers, dashboard commands and recipes, usually `eccp-131`; if unset, current images use `ecc2k-130` | Curve ID from the catalog (`--campaign`) |
| `ECC_BACKEND` | `auto` (CPU-only image: `cpu`) | `cuda`, `metal`, `cpu`, or `auto` (Metal on a Mac whose engine sees a Metal device, CUDA when `nvidia-smi` sees a GPU, else CPU) (`--backend`) |
| `ECC_GPU` | unset | GPU index for this worker (CUDA device, or Metal device from `generic-engine --probe`) (`--gpu`) |
| `OMP_NUM_THREADS` | all available cores | CPU engine threads (also honored by builds without OpenMP) (`--threads`) |
| `ECC_LANES` | GPU (CUDA, Metal) 64, CPU 4 × threads; ECC2-131 and ECCp-131 (walk 4): GPU 4096, CPU 32 × threads | Parallel walks. Fixed for a run once it starts (`--lanes`) |
| `ECC_STEPS_PER_ROUND` | 256; ECC2-131 and ECCp-131 (walk 4): 4096 | Steps between checkpoints. Fixed for a run once it starts (`--steps-per-round`) |
| `ECC_WALK` | the challenge's own default | `v2`, the adding walk, or `negation`, the generic negation walk (`--walk`, `--algorithm`) |
| `ECC_GENERIC_ENGINE` | set by the installers and images | The engine binary to walk with (`--engine`) |
| `ECC_STATE_DIR` | `/data` | Persistent state directory (`--state-dir`) |
| `ECC_STATE_ROOT` | unset; the native installers set it to `~/ecc-data` | Parent for per-challenge state directories, used only when `ECC_STATE_DIR` is unset |
| `ECC_API_KEY_FILE` | `/run/secrets/ecc_api_key` | Key file (`--key-file`) |
| `ECC_API_KEY` | unset | Key as an environment variable instead of a file |
| `ECC_PROTOCOL` | `2` | The only accepted value; `1` (the retired ECC2K-130 sigma walk) exits with `configuration_invalid` |
| `ECC_ACTION` | `work` | `close` retires the run in this state directory (the `close` command) |
| `ECC_API_URL` | `https://ecc-challenges.com` | Gateway (`--api-url`) |

## How each recipe was checked

Every recipe except Apptainer and Slurm was run against the
[local stack](local-stack.md), with uploads verified and indexed by the
server:

| Recipe | Check |
| --- | --- |
| CPU image | Built for amd64; engine self-test; arm64 engine cross-built and matched amd64 output on five curves under QEMU |
| Docker Compose | `docker compose config`; CPU service uploaded ecc2k-95 points with read-only rootfs and dropped capabilities |
| Kubernetes | Both overlays render and pass `kubeconform -strict` for Kubernetes 1.34; the pod's security settings were reproduced under Docker, including stop and resume of the same run |
| Native install | `install.sh` in a clean Debian container; worker uploaded eccp-89 and eccp-97 points; SIGTERM and SIGINT stop cleanly and resume |
| systemd units | `systemd-analyze verify` |
| Podman Quadlet | Quadlet generator output checked; the same `podman run` uploaded eccp-109 points |
| Apptainer and Slurm | Not run: no Slurm cluster available. Reviewed only |
| GPU paths | Not run here (no GPU). The GPU image has its own L4 release checks in `verification/` |
| macOS (arm64, x86-64) | CI `Worker platforms`: `install.sh` and CMake builds with Metal, self-test, all-24-curve CPU walk against a Python reference, Metal-vs-CPU parity on all 24 curves where the runner exposes a Metal device, universal binary, `plutil -lint` on the launchd agent, installed wrapper start-up |
| Windows (x64, ARM64) | CI `Worker platforms`: `install.ps1` under Windows PowerShell 5.1, self-test, all-24-curve CPU walk against a Python reference, file lock and atomic checkpoint, installed wrapper start-up |
| Linux arm64 native | CI `Worker platforms`: as Windows, plus CMake and `install.sh` builds |
| Metal kernel source | Type-checked on every CI host with clang's C++ for OpenCL, which enforces address spaces as Metal does; compiled with `xcrun metal` where the Metal toolchain is installed |

## API key activity

The private dashboard shows activity for each API key across all campaigns and
worker protocols. Workers send an authenticated `POST /v1/heartbeat` when their
work loop starts and every 60 seconds after that, independently of point
discovery, long compute rounds, checkpoints and upload retries. Requests time
out after 10 seconds; a failed heartbeat is retried on the next interval and
does not interrupt the search. Closing a run or running `--check` sends no
heartbeats.

A key is Active when a worker using it pinged within the past three minutes;
otherwise it shows Offline. Multiple workers can share a key: stopping one does
not mark the others offline. Revoked keys and suspended accounts are always
offline. The status reports worker connectivity, not proof that a GPU is
computing. It is calculated when the page loads; use Refresh now to update it.

Last ping is the last accepted heartbeat, by the server's clock. Last used is
the last other authenticated API request that passed the key's rate limit, even
if the operation was later rejected. Both timestamps are UTC. Heartbeats do not
change run cursors, point counts, checkpoints or Last used.

Existing workers must be updated and restarted before they send heartbeats.
For Docker, stop the worker gracefully and recreate it with the dashboard's
current image, keeping the same state volume, protocol and threshold. For
native installs, stop the worker, rerun the installer and resume the same
state directory. No heartbeat history is inferred from earlier point uploads.

Points received sums the committed record counters for the key's runs.
Re-sending a batch does not increase the count. The count includes records
awaiting verification and can include repeated endpoints in different batches.
It excludes unuploaded local points and unattributed historical imports.
Revoked keys keep their history; unused keys show "Never" and zero points.

## Retired: ECC2K-130 protocol 1

The original ECC2K-130 worker (the vendored sigma/Frobenius GPU walk, 32-byte
orbit-key records, `ECC_PROTOCOL=1`, `ECC_DP_WEIGHT` 30/32/34) is retired.
The gateway answers 410 on its routes, the worker image no longer contains
it, and `ECC_PROTOCOL=1` exits with `configuration_invalid` before anything
starts. A state directory holding protocol 1 files (`state.json`, `dps.bin`,
`state.ck`, `registration.json`) makes the worker exit with `state_unusable`
so the directory is kept as a record; start a protocol 2 worker in a new
directory. Runs uploaded under protocol 1 keep their registered threshold in
the archive, stay indexed and counted, and remain visible read-only on the
dashboard. ECC2K-130 is a protocol 2 campaign like the other 23: its
`dp_bits=34` is a hash-bit predicate on another walk and does not query the
sigma archive. The operator's bounded continuation jobs in
[operations](operations.md#reusing-legacy-dp30dp32-records-with-sigma-dp34-runs)
still extend archived DP34 trails to the older, rarer endpoints.

## Worker health and detail pages

Open your dashboard and select a run to see its health, estimated iterations per
second, latest upload, verification queue and recent batches. Each run has its own
heartbeat, including when several runs share an API key. The same state directory
keeps the run identity across restarts.

New workers report health every minute. After three minutes without a heartbeat,
the page shows Disconnected. Computing, Upload trouble and Upload backlog are
worker-reported states; upload receipts and verification results come from the
gateway. Estimated iterations/s uses a 24-hour upload window and the run's
distinguished point rule. It is not an instantaneous hardware measurement.

Older workers show Reporting unavailable until updated and restarted. Re-run the
native installer, or use the current pinned Docker command from your dashboard,
and keep the existing state directory. A key-level heartbeat cannot identify
which worker is connected. For failed or quarantined batches, keep the state
directory, inspect the worker logs and include the run ID when asking for help.

Dashboard counters and worker details update once a minute without replacing setup
forms or newly issued keys. Use Refresh now for an immediate update. If a refresh
fails, the page keeps the previous figures and labels them as unavailable.
