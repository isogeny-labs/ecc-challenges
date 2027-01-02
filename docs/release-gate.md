# What has to pass before the site is released

A merge to `main` is a production release: `.github/workflows/deploy.yml` packs
the commit, ships it to the site host and `scripts/site_deploy.sh` promotes the
images. Until this change, nothing had to pass first. This page records what
now gates a release, what deliberately does not, and why.

## The gap this closes

Two independent facts made every merge an unchecked release.

1. `deploy.yml` had no `needs:` on a test job, and no branch protection
   required a check. It triggers on `push: branches: [main]` and runs on
   `ecc-gke-small`, a GKE target that executes reliably -- the runs for
   `92dde9c` (2027-01-01 03:52Z) and `84c722a` (06:40Z) both succeeded.
2. `ci.yml` -- the tests -- targets the self-hosted pool (`wrx90`,
   `isogeny-mac`) and does not complete. Measured 2026-12-31: 67 runs queued
   repo-wide, and two pull requests merged that day
   (isogeny-labs/ecc-challenges#131, isogeny-labs/workspace#1126) received no
   CI result at all. The trunk side was measured in
   isogeny-labs/workspace#1168: of the last 1000 runs, 918 cancelled, 70
   queued, 10 pending, 2 failed, **0 succeeded**, oldest queued run 25 days
   old.

The deploy path was healthy *because* it sat on a different runner from the
broken one, which is what hid the problem. The cause of the queue itself is
account- or organization-level and is being chased in workspace#1168; it is
not re-investigated here. What this repository needed was an answer that does
not depend on that pool being fixed.

The cost of having had no gate was already on `main` and is worth recording:
when `python -m pytest tests/ -q` was run on commit `dc145df`, three
assertions about the public catalogue pages failed. The home page had been
rebuilt as the ladder (`ce2f24b` and earlier), and `tests/test_results.py`
still expected the old table markup on `/`. Nothing caught it, because nothing
ran. Those assertions are now rewritten against the current contract -- which
`frontend-qa/frontend.spec.js` pins independently at 24 rungs and 10 result
links -- so they check the ladder instead of a page that no longer exists.

## The decision: gate, and gate on a runner that runs

`deploy.yml` now has a `gate` job, and `deploy` has `needs: [gate]`. Nothing is
built or promoted on the site host unless the fast suite passed on this
commit.

The gate runs on `ecc-gke-small` -- the runner `deploy` itself already uses --
and **not** on the self-hosted pool. That is the whole of the choice, and it
was made deliberately:

- **Gating on `ci.yml`'s `check` context, via branch protection or a
  cross-workflow wait, would stop releases entirely.** That pool has produced
  no successful run in 1000 tries. A gate nobody can satisfy is an outage, and
  it would be an outage in the one part of this system that currently works.
- **Gating on the healthy runner costs a release nothing it was getting
  anyway.** `ecc-gke-small` executes; if it ever stops, deploys stop, but so
  does the deploy job itself, which runs there too. The gate adds no new
  single point of failure -- it shares the existing one.
- `python -m pytest tests/ -q` is the part of the suite that needs no
  database, no GPU and no self-hosted hardware. Measured on the runner
  (`ecc-gke-small-runner-96lvl`, 2027-01-01T21:59Z): **506 passed, 89 skipped,
  pytest 140 s, whole job 3 min 15 s** including checkout, `setup-python` and
  the editable install. That is what a release now costs. It is installed
  editable so that `tests/test_rust_accel.py` exercises the native accelerator
  instead of skipping it.

  The gate's first run on that runner failed 15 tests, all in
  `tests/test_installer.py` and `tests/test_installer_script.py`. Both build a
  trimmed environment for the `sh` they run and trimmed `LD_LIBRARY_PATH` with
  it, so a `python3` from a tool cache -- a shared build -- could not find
  `libpython` and exited 127, which `install.sh` then reported as
  "missing: python3>=3.10". A host with a system `python3`, such as `wrx90`,
  never saw it. The suite had in effect only ever run in one place. That is
  worth knowing about a gate: its first honest run on new hardware is also a
  portability test of the suite.

The gate runs on the pull request as well as on the push to `main`, so its
verdict is visible before the merge rather than only after it. A pull request's
run must not queue behind a rollout, so the workflow's concurrency group is
`site-deploy-main` for pushes and per-ref otherwise; "one rollout at a time" is
unchanged. A pull request from a fork does not run its code on this runner,
the same guard `ci.yml` uses.

**Branch protection is deliberately not used.** The repository's required
contexts would have to name the gate, and the same setting is what would let a
stuck `ci.yml` block merges; the `needs:` edge gets the release safety without
putting the merge button behind a queue nobody controls. This is a judgement
that can be revisited the moment workspace#1168 lands: once `ci.yml` reports
again, requiring `check` on `main` is the stronger arrangement and this file
should be updated to say so.

### What the gate does not cover

`ci.yml` keeps the heavier jobs, and they still do not run: the image builds
and the 24-curve worker self-tests (`images`), the browser layout,
accessibility and analytics checks (`frontend`, on the self-hosted Mac), and
`cfn-lint` plus `scripts/check_deploy.sh` (`static`). A release therefore still
goes out without those. They are not moved here on purpose -- `images` needs a
Docker daemon and about an hour, `frontend` needs the Mac -- and moving them
would trade a 70-second gate for one that cannot run on the deploy runner.
Treat this as the floor, not the ceiling.

## The second line: what the deployed site has to serve

`site_deploy.sh` has always protected against a release that will not boot: it
tags the running images `:rollback`, polls `/health` sixty times and rolls back
if the host never becomes healthy. That path is unchanged.

What it could not catch is a release that boots and serves the wrong thing.
`/health` is

```json
{"ok":true}
```

and nothing else: it runs `SELECT 1` against the database and reports the
result. A template regression, a catalogue rule that links the wrong pages, a
challenge shown with the wrong solved/open state -- all pass it.

So once the host reports healthy, `site_deploy.sh` now runs
`scripts/check_site_pages.sh` against the live origin (the same
`--resolve ecc-challenges.com:443:127.0.0.1` the health poll uses, so the real
TLS name is fetched from the host itself), and a failure takes the **same**
rollback as a failed health check. Three attempts ten seconds apart, because
the first request after a restart can time out while the page caches fill and
an unnecessary rollback is worse than half a minute.

### The live pages the new check covers

| page | what is asserted |
|:--|:--|
| `/` | 200; one `<a class="rung">` per challenge in the catalogue (24 today); exactly one `/results/<id>` link for each solved challenge and none for an open one; a `/challenges/<id>` link for every open challenge |
| `/status` | 200; the `challenge-status` table is present exactly once; one row per challenge with exactly the solved ones in the `solved` state and the rest `open` or `not-started`; a `/results/` link for every solved challenge and none for an open one |
| `/health` | 200 and `{"ok":true}` -- kept, so the one script is the whole post-deploy check |

The expected numbers are read from the release being deployed
(`src/ecc_challenges/catalog.py`, imported with the system `python3` and no
third-party packages), never written into the script, so adding or retiring a
challenge needs no edit to it.

Two properties worth stating:

- **A database outage does not fail the check.** Both catalogue pages render
  their "unavailable" form without a database, and the assertions are over the
  catalogue, not over live figures. `/health` would already be 503 in that
  case and the existing health poll owns that decision.
- **An open challenge's row may be `open` or `not-started`** depending on
  whether there is live work on it, so only their sum is fixed by the
  catalogue. The solved set is exact.

`tests/test_check_site_pages.py` pins all of this: one positive control (the
pages as this checkout serves them pass) and six regression controls -- a
challenge missing from the ladder, an open challenge linked as solved, a solved
challenge reopened on `/status`, a `/status` that lost its table, a page
answering 500, and an unhealthy `/health`. Every one of those mutations leaves
`/health` answering 200, which is the point: the old check passed all of them.
