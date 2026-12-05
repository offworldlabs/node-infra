# Node Infra

Infrastructure scripts for Retina Node fleet management.

## Mender Auto-Accept

Automatically accepts pending Mender devices. Runs on your central server (not on devices).

### Install

```bash
# 1. Clone to server
git clone https://github.com/offworldlabs/node-infra.git ~/retina/node-infra
cd ~/retina/node-infra/mender-auto-accept

# 2. Install Python dependencies
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# 3. Configure
cp .env.example .env
nano .env  # Add your MENDER_PAT

# 4. Install systemd timer (runs every 30s)
sudo cp systemd/*.service systemd/*.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now mender-auto-accept.timer

# 5. Verify
systemctl status mender-auto-accept.timer
journalctl -u mender-auto-accept -f
```

### Test locally

```bash
cd ~/retina/node-infra/mender-auto-accept
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
export MENDER_PAT=your-token
export NODE_ID_PREFIX=ret
python auto_accept.py
```

### Configuration

Edit `.env`:

| Variable | Required | Description |
|----------|----------|-------------|
| `MENDER_PAT` | Yes | Personal Access Token from Mender UI |
| `MENDER_SERVER` | No | Default: `https://hosted.mender.io` |
| `NODE_ID_PREFIX` | No | Only accept nodes with this prefix (e.g., `ret`) |
| `RETINA_SYNC_TARGETS` | No | Comma-separated `url=token` pairs, one per retina-server environment. Unset means no snapshot is pushed. See below |

### How it works

1. Timer triggers every 30 seconds
2. Script fetches pending devices from Mender API
3. Filters by `node_id` prefix (if configured)
4. Accepts matching devices

### Fleet snapshot to retina-server

After every sweep, `auto_accept.py` sends retina-server a snapshot of the whole
Mender fleet. It runs even if the deploy phase fails. The script reads every
device from Mender (devauth v2 plus inventory v1, paged, no status filter) and
POSTs one JSON snapshot to each target. `NODE_ID_PREFIX` only limits which
devices get accepted. The snapshot is not filtered by it.

`RETINA_SYNC_TARGETS` is a comma-separated list of `url=token` pairs, one per
retina-server environment:

```
RETINA_SYNC_TARGETS=https://retina.example/api/internal/mender/snapshot=<prod token>,https://staging.retina.example/api/internal/mender/snapshot=<staging token>,https://test.retina.example/api/internal/mender/snapshot=<test token>
```

* The url is the full endpoint, `https://<host>/api/internal/mender/snapshot`.
  Plain `http` is only accepted for localhost.
* The token is that environment's `MENDER_SYNC_TOKEN`. Each pair is split at the
  first `=`, so a token may contain `=`.
* Prod and staging are the usual targets. Test is optional. The test server
  stays on `MENDER_SOURCE=api`, so it doesn't need one.
* If the variable is unset or empty, nothing is fetched or pushed.

Each POST has a 10 second timeout. A failing target doesn't stop the others. A
409 means that server already has a newer snapshot, and counts as success. The
result for each target is printed with the accepted, rejected and absent
counts the server returned. A non-zero rejected count means a device was dropped
or stored with an issue, and the retina-server log names it.

The POST carries a browser User-Agent, because Cloudflare answers a script's
default one with 403 error 1010.

There is no retry queue. The next sweep, 30 seconds later, is the retry. A
target that stays unreachable shows up on the retina-server side as a stale
mirror, and that is where the alerting lives.

If any Mender fetch fails, nothing is pushed that sweep. A partial fleet would
mark devices absent.

The Mender token stays on this host and is never sent to retina-server. The sync
tokens are separate, one per environment.


## Failed-deployment retry

Re-issues Mender deployments that failed **before the artifact reached the
node**, so an update lost to a broken download recovers without anyone
deploying it by hand.

Hosted Mender has a "Retries" field on a deployment, but it is a paid-plan
feature: on the `os` plan, creating a deployment with one is rejected with
`403 Feature not available in your Plan.` The client's own retry does not cover
this either. It resumes a broken download, but once the CDN answers with an
unexpected HTTP status it treats that as fatal and fails the deployment with
most of its ten retries unused.

### What it will and will not retry

Only one failure is considered fixable: the artifact never finished arriving.
Nothing was written to the node and nothing about the node caused it, so an
identical request has an independent chance of succeeding.

Everything else is refused, **including failures it cannot read**. The costs are
asymmetric: a missed retry costs one hand deployment, while a wrong retry
reboots a live node on a timer for a reason that will not change. So the test is
an allowlist and the default is to do nothing.

| In the final attempt of the device log | Retried |
|---|---|
| `Unexpected status code while fetching artifact` | yes |
| `Giving up on resuming the download` | yes |
| `No space left on device`, too big, incompatible, bad signature | no |
| `Process returned non-zero exit status`, `ArtifactRollback` | no |
| Anything else, an unreadable log, no log at all | no |

Two properties of Mender's device log make the naive version of this wrong, and
both were measured against real fleet logs:

* **The log is cumulative across attempts.** One node's carries three attempts
  at the same deployment, plus lines dated four months earlier from a clock
  skew. Only the text after the final `Deployment with ID ... started` is
  classified, so an old disk-full line cannot veto a retry forever, and an old
  transport error cannot authorise one.
* **`Installing artifact...` does not mark the install phase.** It is printed
  about a second after the deployment starts, before the download. On one node
  it appears five hours before the download gives up. Phase cannot be inferred
  from it.

### Other limits

* A retry is skipped while the device is already running a deployment, if the
  artifact has landed since the failure, or if the device is no longer accepted.
* `DEPLOY_RETRY_MAX_ATTEMPTS` (2) per device+artifact, then it stops and leaves
  it for a person.
* `DEPLOY_RETRY_MAX_PER_PASS` (5) caps one pass, so a fleet-wide outage cannot
  become a fleet-wide burst.
* Attempt counts are written before the next deployment is created, and the pass
  aborts up front if they cannot be written at all. Deployments that cannot be
  counted are how a retry becomes a storm.

### Install

```bash
sudo cp systemd/retina-deploy-retry.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now retina-deploy-retry.timer
```

**The unit runs without `--apply`, so it creates nothing.** It reports a verdict
on every real failure and leaves them alone. That is deliberate: the create path
has never run against the fleet, and the classifier reads log wording that only
Mender controls, so the journal earns the trust first.

```bash
journalctl -u retina-deploy-retry
```

If its verdicts match the calls you would have made, add `--apply` to
`ExecStart` and `systemctl daemon-reload`. Until then a failure it would have
retried still needs a deployment by hand.

### Check what it would do, by hand

```bash
cd ~/retina/node-infra/mender-auto-accept
MENDER_PAT=your-token .venv/bin/python deploy_retry.py
```

## Per-node rollout report

`rollout_report.py` says, for every accepted node, whether the latest stable
release has landed, and if not, why. It reads the rootfs-image and
docker-compose version attributes (never `artifact_name`, which is only the last
artifact of any type) and uses `deploy_retry.classify` for failure reasons, so
the report and the retry agree.

| Verdict | Meaning |
|---|---|
| landed | on both target versions; flagged if `retina_stack` is not `up` |
| test build | running a `-dev` build |
| pending | the rollout is waiting for it to check in, including a node offline since before the rollout |
| retryable | failed for a reason `deploy_retry` would retry |
| not targeted | no deployment of the target reached it, e.g. accepted after the rollout was created |
| needs a person | failed for a reason no retry fixes |

```bash
cd ~/retina/node-infra/mender-auto-accept
MENDER_PAT=your-token .venv/bin/python rollout_report.py
MENDER_PAT=your-token .venv/bin/python rollout_report.py --owl-os owl-os-pi5-v0.17.0 --retina-node retina-node-v0.4.6.0 --json
```

"All devices" rollouts only cover devices accepted when the rollout was
created. A node accepted later is never offered that rollout and shows as
not targeted; onboarding is what covers new nodes.

## License

Copyright (C) 2026 Offworld Labs

This program is free software: you can redistribute it and/or modify it
under the terms of the GNU Affero General Public License as published by
the Free Software Foundation, either version 3 of the License, or (at your
option) any later version.

This program is distributed in the hope that it will be useful, but
WITHOUT ANY WARRANTY; without even the implied warranty of
MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the GNU Affero
General Public License for more details.

The full licence text is in [LICENSE](LICENSE).
