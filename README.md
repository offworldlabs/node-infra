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

### How it works

1. Timer triggers every 30 seconds
2. Script fetches pending devices from Mender API
3. Filters by `node_id` prefix (if configured)
4. Accepts matching devices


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

## Daily fleet report to retina-server

`fleet_report.py` reads what Mender knows about each device and posts it to
retina-server, for the admin console's fleet pages: each node's OS and
retina-node versions, its last check-in, its poll intervals, its last update,
its failed updates and the deployments still open for it.

Nothing on the server depends on it. Registration does not read it, and a day
it does not run costs the fleet pages a day's freshness; after 36 hours they
fall back to what each node reports of itself.

### What it asks of Mender

Hosted Mender asks its customers to keep API requests down, so the script is
built around asking for little:

| | |
|---|---|
| How often | Once a day, by the timer. Never in a loop |
| Inventory | Pages of 200 devices, one request a page |
| Deployments | By deployment, never by device. A finished deployment is read once and remembered in the state file. An open one is read again only when its counts have moved since the last run |
| Failure reasons | One log read per new failure, classified by `deploy_retry.classify` |
| Pacing | `FLEET_REPORT_PACE_SECONDS` (0.25) between requests |
| Budget | `FLEET_REPORT_MAX_CALLS` (2000) a run. A run that reaches it keeps what it finished and carries on at the next run |
| No log, or gone | A failure Mender has no log for is counted, with "could not read the deployment log" as its reason. An open deployment deleted from Mender is let go. Neither stops a run |
| `429` | Waits as long as `Retry-After` says, tries that request again, three times at most, then stops for the day |

A day on which nothing moved in Mender is three requests: the inventory and
two pages of the deployment list. Each deployment that is new or has moved
adds a page of its devices per 20, and each new failure one log. The first run
reads the whole deployment history, a page or two per deployment, paced and
capped like any other.

A run that cannot finish reading the deployments still posts the inventory,
and leaves the deployment figures out; the server keeps the ones it holds.

### Install

On each server, set `FLEET_MENDER_TOKEN` in `backend/.env` (retina-server's
runbook, "Mender fleet data"). Here, add to `.env`:

```bash
FLEET_REPORT_URLS=https://<api host>/api/internal/fleet/mender
FLEET_MENDER_TOKEN=<the same token>
```

Run it once by hand without `--send`. It reads Mender, prints what it would
send and posts nothing. Point it at the state file the timer will use, or the
timer's first run reads the whole deployment history a second time:

```bash
cd ~/retina/node-infra/mender-auto-accept
set -a; . ./.env; set +a
sudo mkdir -p /var/lib/retina-fleet-report
sudo -E FLEET_REPORT_STATE_FILE=/var/lib/retina-fleet-report/fleet_report_state.json \
  .venv/bin/python fleet_report.py
```

If that run stops early (the request budget, or Mender rate limiting), it says
so and keeps what it read. Run it again, or leave it to the timer: every run
carries on from where the last stopped, and none reports deployment figures
until one has read the list to its end.

Then install the timer, which runs it with `--send` at 23:30 UTC, ahead of the
server's nightly fleet check:

```bash
sudo cp systemd/retina-fleet-report.* /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now retina-fleet-report.timer
journalctl -u retina-fleet-report
```
