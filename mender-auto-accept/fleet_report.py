#!/usr/bin/env python3
"""Report what Mender knows about each device to retina-server, once a day.

The admin console's fleet pages show each node's versions, its last update and
its failed updates. The server cannot ask Mender for these (it is to hold no
Mender token), so this reads them here, where the token already is, and posts
them. Nothing on the server depends on it: a day this does not run costs the
fleet pages a day's freshness, and they fall back to what each node says of
itself.

It is written to stay small against Mender however large the fleet gets:

  * The inventory is read in pages of 200 devices, one request a page.
  * Deployments are read by deployment, never by device. A finished deployment
    never changes, so it is read once and remembered. An open one is read
    again only when its counts have moved since the last run. A daily run
    reads only what is new or has changed.
  * Requests are paced (FLEET_REPORT_PACE_SECONDS apart) and counted. A run
    stops at FLEET_REPORT_MAX_CALLS, keeps what it finished, and carries on at
    the next run, so a first run over a long history cannot become a burst.
  * A 429 is obeyed: the run waits as long as Retry-After says and tries that
    request again, three times at most, then stops for the day.

Reports by default, and posts only with --send, matching deploy_retry.py and
tunnel_sync.py.

Environment variables:
    MENDER_PAT: Personal Access Token for the Mender API (required)
    MENDER_SERVER: Mender server URL (default: https://hosted.mender.io)
    FLEET_REPORT_URLS: Where to post, comma separated: each server's
        https://<host>/api/internal/fleet/mender (required with --send)
    FLEET_MENDER_TOKEN: The server's FLEET_MENDER_TOKEN (required with --send)
    FLEET_REPORT_PACE_SECONDS: Wait between Mender requests (default: 0.25)
    FLEET_REPORT_MAX_CALLS: Mender requests one run may make (default: 2000)
    FLEET_REPORT_STATE_FILE: Where finished deployments are remembered
"""
import argparse
import json
import os
import socket
import sys
import time
from datetime import datetime, timezone

import deploy_retry
import requests

MENDER_SERVER = os.environ.get("MENDER_SERVER", "https://hosted.mender.io")
MENDER_PAT = os.environ.get("MENDER_PAT")
HEADERS = {"Authorization": f"Bearer {MENDER_PAT}"} if MENDER_PAT else {}
REPORT_URLS = [u.strip() for u in os.environ.get("FLEET_REPORT_URLS", "").split(",") if u.strip()]
REPORT_TOKEN = os.environ.get("FLEET_MENDER_TOKEN", "")
PACE_SECONDS = float(os.environ.get("FLEET_REPORT_PACE_SECONDS", "0.25"))
MAX_CALLS = int(os.environ.get("FLEET_REPORT_MAX_CALLS", "2000"))
# Beside the script by default; under systemd, in the unit's StateDirectory.
_STATE_DIR = os.environ.get("STATE_DIRECTORY") or os.path.dirname(os.path.abspath(__file__))
STATE_FILE = os.environ.get("FLEET_REPORT_STATE_FILE", os.path.join(_STATE_DIR, "fleet_report_state.json"))

INVENTORY_PAGE = 200
# The deployments endpoints refuse a larger page on this tenant.
DEPLOYMENT_PAGE = 20
# Devices in one request. The server takes up to 500, but its nginx refuses a
# body over 1 MiB, and a device with its deployments can run past 2 kB.
BATCH = 250
MAX_RETRY_AFTER = 300
MAX_429_RETRIES = 3
SOURCE = f"fleet-report@{socket.gethostname()}"[:128]

OS_ATTR = "rootfs-image.owl-os-pi5.version"
STACK_ATTR = "data-docker.mender-docker-compose.retina-node.version"
# A device's part in a deployment is over at one of these.
FINAL = frozenset({"success", "already-installed", "failure", "aborted", "noartifact", "decommissioned"})
OPEN_KEPT = 8


class Stopped(Exception):
    """The run cannot go on reading Mender today: the budget, a 429 that did
    not clear, or a request that failed."""


class Mender:
    """Paced, counted requests to the management API."""

    def __init__(self, session=None, sleep=time.sleep):
        self.session = session or requests.Session()
        self.sleep = sleep
        self.calls = 0

    def request(self, method: str, path: str, missing_ok: bool = False, **kwargs):
        """One request, obeying 429. Raises Stopped rather than return a guess:
        a deployment half read must not be remembered as read.

        With missing_ok, a 404 is an answer and comes back as None. Mender
        keeps no log for some failures and deployments can be deleted; a run
        that stopped on one of those would stop at the same place every day.
        """
        for _ in range(MAX_429_RETRIES + 1):
            if self.calls >= MAX_CALLS:
                raise Stopped(f"reached this run's budget of {MAX_CALLS} Mender requests")
            if self.calls:
                self.sleep(PACE_SECONDS)
            self.calls += 1
            try:
                resp = self.session.request(method, f"{MENDER_SERVER}/api/management/{path}",
                                            headers=HEADERS, timeout=30, **kwargs)
            except requests.RequestException as e:
                raise Stopped(f"{path}: {e}") from e
            if resp.status_code == 429:
                self.sleep(retry_after(resp.headers.get("Retry-After")))
                continue
            if resp.status_code == 404 and missing_ok:
                return None
            if resp.status_code >= 400:
                raise Stopped(f"{path}: HTTP {resp.status_code}")
            return resp
        raise Stopped(f"{path}: still rate limited after {MAX_429_RETRIES} waits")

    def pages(self, method: str, path: str, per_page: int, **kwargs):
        """Every page of a list, one at a time."""
        page = 1
        while True:
            if method == "POST":
                resp = self.request(method, path, json={"page": page, "per_page": per_page})
            else:
                resp = self.request(method, path, params={**kwargs, "page": page, "per_page": per_page})
            rows = resp.json()
            if not isinstance(rows, list):
                raise Stopped(f"{path}: not a list")
            yield rows
            if len(rows) < per_page:
                return
            page += 1


def retry_after(value: str | None) -> float:
    """How long a 429 asks us to wait, in seconds, within reason."""
    try:
        seconds = float(value or "")
    except ValueError:
        seconds = 30.0
    return min(max(seconds, 1.0), MAX_RETRY_AFTER)


def seconds(value) -> int | None:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def describe(device: dict) -> dict:
    """One inventory entry as the server takes it. Pure, for testing."""
    attrs = {f"{a.get('scope')}/{a.get('name')}": a.get("value") for a in device.get("attributes") or []}

    def text(key: str) -> str | None:
        value = attrs.get(key)
        return value if isinstance(value, str) and value else None

    kernel = (text("inventory/kernel") or "").split(" ")
    return {
        "mender_device_id": device.get("id"),
        "node_id": text("identity/node_id"),
        "status": text("identity/status"),
        "created_at": text("system/created_ts"),
        "last_checkin_at": text("system/check_in_time"),
        "inventory_updated_at": text("system/updated_ts") or device.get("updated_ts"),
        "os_version": text(f"inventory/{OS_ATTR}"),
        "retina_node": text(f"inventory/{STACK_ATTR}"),
        "artifact_name": text("inventory/artifact_name"),
        "device_type": text("inventory/device_type"),
        "mender_client": text("inventory/mender_client_version"),
        "kernel": kernel[2] if len(kernel) > 2 else None,
        "update_poll_s": seconds(attrs.get("inventory/interval-update-poll-seconds")),
        "inventory_poll_s": seconds(attrs.get("inventory/interval-inventory-poll-seconds")),
    }


def blank() -> dict:
    return {"total": 0, "failed": 0, "last": None, "failure": None}


def when(entry: dict) -> str:
    return entry.get("finished") or entry.get("created") or ""


def count(tally: dict, deployment: dict, entry: dict, reason: str | None) -> None:
    """Add one device's finished part in a deployment to its tally. Pure."""
    at, status = when(entry), entry.get("status")
    part = {"name": deployment.get("name"), "artifact": deployment.get("artifact_name"),
            "status": status, "finished_at": at or None}
    tally["total"] += 1
    if tally["last"] is None or at >= (tally["last"].get("finished_at") or ""):
        tally["last"] = part
    if status == "failure":
        tally["failed"] += 1
        if tally["failure"] is None or at >= (tally["failure"].get("finished_at") or ""):
            tally["failure"] = {**part, "reason": reason}
            del tally["failure"]["status"]


def take(state: dict, deployment: dict, entries: list[dict], reason_for) -> list[dict]:
    """Fold one deployment's device list into the state, and return the parts
    still open in it as (device id, open part).

    Each device's part is counted once, when it is final. A deployment that is
    itself finished is then remembered as done and never read again; one still
    open remembers which devices it has counted.
    """
    dep_id = deployment["id"]
    counted = state["counted"].setdefault(dep_id, [])
    seen = set(counted)
    still_open = []
    for entry in entries:
        device_id, status = entry.get("id"), entry.get("status")
        if not device_id:
            continue
        if status not in FINAL:
            still_open.append((device_id, {"name": deployment.get("name"),
                                           "artifact": deployment.get("artifact_name"), "status": status}))
            continue
        if device_id in seen:
            continue
        reason = reason_for(dep_id, device_id) if status == "failure" else None
        count(state["devices"].setdefault(device_id, blank()), deployment, entry, reason)
        counted.append(device_id)
        seen.add(device_id)
    if deployment.get("status") == "finished":
        state["done"].append(dep_id)
        del state["counted"][dep_id]
    return still_open


def statistics(deployment: dict) -> dict | None:
    """How many devices are at each status in a deployment, where Mender says."""
    counts = (deployment.get("statistics") or {}).get("status")
    return counts if isinstance(counts, dict) and counts else None


def read_deployments(mender: Mender, state: dict, reason_for) -> dict[str, list[dict]]:
    """Read every deployment not yet remembered as done, and return each
    device's open parts.

    The list is paged newest first. Once a run has read it to the end, later
    runs leave it at the first page that holds nothing new. Until then every
    page is read: a first run cut short has read the newest pages and not the
    older ones, so a page with nothing new says nothing about the pages after
    it. A deployment can stay open for months, far down the list, so the ones
    remembered as open are then read by id.
    """
    caught_up = state["complete"]
    # Not caught up again until this run reaches the end. A run that stops
    # part-way leaves it so, and the next one pages the whole list.
    state["complete"] = False
    done = set(state["done"])
    read: set[str] = set()
    open_parts: dict[str, list[dict]] = {}

    def read_one(deployment: dict) -> None:
        dep_id = deployment["id"]
        read.add(dep_id)
        # An open deployment whose counts have not moved since it was last read
        # has nothing new in it. Its device list is as long as the fleet, and
        # one can sit open for months, so this is what keeps a daily run small
        # on a large fleet. Mender leaves the counts out of some replies; then
        # the list is read as before.
        counts = statistics(deployment)
        held = state["open"].get(dep_id)
        if counts and held and held["counts"] == counts and deployment.get("status") != "finished":
            parts = [(device_id, part) for device_id, part in held["parts"]]
        else:
            entries = [e for rows in mender.pages(
                "GET", f"v1/deployments/deployments/{dep_id}/devices/list", DEPLOYMENT_PAGE)
                for e in rows if isinstance(e, dict)]
            parts = take(state, deployment, entries, reason_for)
            if dep_id in state["counted"]:
                state["open"][dep_id] = {"counts": counts, "parts": [list(p) for p in parts]}
            else:
                state["open"].pop(dep_id, None)
        for device_id, part in parts:
            open_parts.setdefault(device_id, []).append(part)

    for page in mender.pages("GET", "v1/deployments/deployments", DEPLOYMENT_PAGE, sort="desc"):
        fresh = [d for d in page if isinstance(d, dict) and d.get("id") and d["id"] not in done]
        if caught_up and page and not fresh:
            break
        for deployment in fresh:
            read_one(deployment)
    for dep_id in [d for d in state["counted"] if d not in read]:
        found = mender.request("GET", f"v1/deployments/deployments/{dep_id}", missing_ok=True)
        if found is None:
            # Deleted from Mender while still open. What was counted stands;
            # there is nothing more to read of it, today or any other day.
            state["done"].append(dep_id)
            del state["counted"][dep_id]
            state["open"].pop(dep_id, None)
            continue
        deployment = found.json()
        if isinstance(deployment, dict) and deployment.get("id") == dep_id:
            read_one(deployment)
    state["complete"] = True
    return open_parts


def failure_reason(mender: Mender):
    """Why a device failed a deployment, in deploy_retry's own words, so the
    fleet pages and the retry agree."""
    def reason_for(deployment_id: str, device_id: str) -> str | None:
        # No log is an answer too, as deploy_retry.device_log treats it, and
        # classify has a reason for it.
        found = mender.request(
            "GET", f"v1/deployments/deployments/{deployment_id}/devices/{device_id}/log", missing_ok=True)
        return deploy_retry.classify(found.text if found is not None else None)[1]
    return reason_for


def with_deployments(device: dict, tally: dict | None, open_parts: list[dict] | None,
                     complete: bool) -> dict:
    """A device with what its deployments came to. Without a complete reading
    the deployment keys are left out, and the server then keeps the ones it
    holds for the device rather than take a count that is short."""
    if not complete:
        return device
    tally = tally or blank()
    return {**device,
            "deployments_total": tally["total"] + len(open_parts or []),
            "deployments_failed": tally["failed"],
            "last_deployment": tally["last"],
            "last_failure": tally["failure"],
            "open_deployments": (open_parts or [])[:OPEN_KEPT]}


def load_state() -> dict:
    try:
        with open(STATE_FILE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    return {"complete": state.get("complete") is True,
            "done": list(state.get("done") or []),
            "counted": dict(state.get("counted") or {}),
            "open": dict(state.get("open") or {}),
            "devices": dict(state.get("devices") or {})}


def save_state(state: dict) -> None:
    tmp = f"{STATE_FILE}.tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_FILE)


def post(devices: list[dict], generated_at: str, session=None) -> bool:
    """Post the devices to every server, a batch at a time. True if all took them."""
    session = session or requests.Session()
    ok = True
    for url in REPORT_URLS:
        for start in range(0, len(devices), BATCH):
            body = {"generated_at": generated_at, "source": SOURCE, "devices": devices[start:start + BATCH]}
            try:
                # A named agent: Cloudflare turns away the library's default one.
                resp = session.post(url, json=body, timeout=30, headers={
                    "Authorization": f"Bearer {REPORT_TOKEN}", "User-Agent": "retina-fleet-report/1"})
            except requests.RequestException as e:
                print(f"  {url}: {e}", file=sys.stderr)
                ok = False
                break
            if resp.status_code != 200:
                print(f"  {url}: HTTP {resp.status_code} {resp.text[:200]}", file=sys.stderr)
                ok = False
                break
            result = resp.json()
            print(f"  {url}: {result.get('stored')} stored, {result.get('unchanged')} unchanged, "
                  f"{len(result.get('rejected') or [])} rejected")
    return ok


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--send", action="store_true", help="post to the servers (default: report only)")
    args = parser.parse_args()

    if not MENDER_PAT:
        print("MENDER_PAT is not set", file=sys.stderr)
        return 1
    if args.send and (not REPORT_URLS or not REPORT_TOKEN):
        print("--send needs FLEET_REPORT_URLS and FLEET_MENDER_TOKEN", file=sys.stderr)
        return 1

    mender = Mender()
    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        devices = [describe(d) for page in mender.pages("POST", "v2/inventory/filters/search", INVENTORY_PAGE)
                   for d in page if isinstance(d, dict)]
    except Stopped as e:
        # Without the inventory there is nothing to send that is not a guess.
        print(f"Stopped before the inventory was read: {e}", file=sys.stderr)
        return 1

    state = load_state()
    complete, open_parts = True, {}
    try:
        open_parts = read_deployments(mender, state, failure_reason(mender))
    except Stopped as e:
        complete = False
        print(f"Deployments not fully read, so the servers keep the ones they hold: {e}", file=sys.stderr)
    # What was finished is kept either way, so the next run starts from here.
    save_state(state)

    devices = [with_deployments(d, state["devices"].get(d["mender_device_id"]),
                                open_parts.get(d["mender_device_id"]), complete)
               for d in devices if d.get("mender_device_id")]
    failed = sum(1 for d in devices if d.get("deployments_failed"))
    updates = f"{failed} with a failed update" if complete else "failed updates not counted today"
    print(f"{len(devices)} devices, {updates}, "
          f"{len(state['done'])} deployments remembered, {mender.calls} Mender requests")
    if not args.send:
        print("Report only: nothing posted. Run with --send to post.")
        return 0 if complete else 1
    return 0 if post(devices, generated_at) and complete else 1


if __name__ == "__main__":
    sys.exit(main())
