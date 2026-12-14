#!/usr/bin/env python3
"""Auto-accept pending Mender devices and deploy OS updates for new nodes.

Polls the Mender Management API for pending devices, accepts them, then checks
if their OS is outdated. If so, creates a one-off deployment targeting that device.

Reflashed devices (same node_id, new keypair) show up as "accepted" with a
new pending auth set rather than a brand-new pending device. These are
accepted too, but only queued for deployment if retina-gui's setup wizard
reports (via the wizard_pending inventory attribute) that this is genuinely
a first-run wizard pass — otherwise an in-service node whose key merely
rotated would get force-updated and rebooted unexpectedly.

A device whose identity names another device_type (desktop nodes, which run only
the auth daemon) is accepted so it can register, but never queued for an OS update.

Only stable releases (vX.X.X) are considered — RC, dev, beta etc. are filtered out.

Environment variables:
    MENDER_PAT: Personal Access Token for Mender API (required)
    MENDER_SERVER: Mender server URL (default: https://hosted.mender.io)
    NODE_ID_PREFIX: Only accept devices with node_id starting with this (optional)
    DEVICE_TYPE: Device type to match artifacts (default: pi5-v3-arm64)
"""
import json
import os
import re
import sys
import time

import requests

MENDER_SERVER = os.environ.get("MENDER_SERVER", "https://hosted.mender.io")
MENDER_PAT = os.environ.get("MENDER_PAT")
NODE_ID_PREFIX = os.environ.get("NODE_ID_PREFIX", "")  # e.g., "ret"
DEVICE_TYPE = os.environ.get("DEVICE_TYPE", "pi5-v3-arm64")
PENDING_DEPLOY_FILE = os.environ.get(
    "PENDING_DEPLOY_FILE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), ".pending-deploys.json"),
)
HEADERS = {"Authorization": f"Bearer {MENDER_PAT}"} if MENDER_PAT else {}


def get_pending_devices() -> list[dict]:
    """Fetch devices with pending authorization status."""
    resp = requests.get(
        f"{MENDER_SERVER}/api/management/v2/devauth/devices",
        params={"status": "pending"},
        headers=HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def get_accepted_devices_with_pending_auth() -> list[dict]:
    """Fetch accepted devices that have pending auth sets.

    Handles the case where a device was previously accepted but has been
    reflashed with a new keypair. Mender keeps the device as "accepted"
    but adds a new auth set with status "pending" that needs approval.
    """
    resp = requests.get(
        f"{MENDER_SERVER}/api/management/v2/devauth/devices",
        params={"status": "accepted"},
        headers=HEADERS,
        timeout=30,
    )
    resp.raise_for_status()

    devices_with_pending = []
    for device in resp.json():
        for auth_set in device.get("auth_sets", []):
            if auth_set["status"] == "pending":
                devices_with_pending.append(device)
                break
    return devices_with_pending


def accept_auth_set(device_id: str, auth_set_id: str) -> None:
    """Accept a device's authentication set."""
    resp = requests.put(
        f"{MENDER_SERVER}/api/management/v2/devauth/devices/{device_id}/auth/{auth_set_id}/status",
        json={"status": "accepted"},
        headers=HEADERS,
        timeout=30,
    )
    resp.raise_for_status()


def get_node_id(device: dict) -> str | None:
    """Extract node_id from device identity data."""
    # Check top-level identity_data
    if "node_id" in device.get("identity_data", {}):
        return device["identity_data"]["node_id"]
    # Fall back to auth_sets
    for auth_set in device.get("auth_sets", []):
        identity = auth_set.get("identity_data", {})
        if "node_id" in identity:
            return identity["node_id"]
    return None


def no_os_deployment_reason(device: dict) -> str | None:
    """Why this device must never be queued for an OS deployment, or None if it may be.

    Desktop nodes name their platform in identity (device_type=desktop-macos-arm64
    and the like). They run only the Mender auth daemon, so they need accepting to
    register, but they never send inventory and cannot take DEVICE_TYPE's OS image.
    Read like node_id: top-level identity_data first, then the auth sets. A device
    with no device_type in identity (every Pi) keeps the normal path.
    """
    identities = [device.get("identity_data") or {}]
    identities += [auth_set.get("identity_data") or {} for auth_set in device.get("auth_sets", [])]
    for identity in identities:
        if "device_type" in identity:
            device_type = identity["device_type"]
            if device_type == DEVICE_TYPE:
                return None
            return f"identity device_type {device_type!r} is not {DEVICE_TYPE}"
    return None


def is_device_accepted(device_id: str) -> bool:
    """Check if a device is still in 'accepted' state on Mender.

    Returns False if device is decommissioned, rejected, pending, or not found.
    """
    try:
        resp = requests.get(
            f"{MENDER_SERVER}/api/management/v2/devauth/devices/{device_id}",
            headers=HEADERS,
            timeout=30,
        )
        if resp.status_code == 404:
            return False
        resp.raise_for_status()
        return resp.json().get("status") == "accepted"
    except requests.RequestException:
        return True  # Network error — assume accepted, retry next cycle


# --- OS deployment for new nodes ---


def get_device_inventory(device_id: str) -> dict:
    """Get device inventory attributes from Mender."""
    resp = requests.get(
        f"{MENDER_SERVER}/api/management/v1/inventory/devices/{device_id}",
        headers=HEADERS,
        timeout=30,
    )
    resp.raise_for_status()
    return resp.json()


def extract_artifact_name(inventory: dict) -> str | None:
    """Extract artifact_name from inventory attributes."""
    for attr in inventory.get("attributes", []):
        if attr.get("name") == "artifact_name":
            return attr.get("value")
    return None


def extract_wizard_pending(inventory: dict) -> bool:
    """Extract the wizard_pending inventory attribute reported by retina-gui's
    mender-inventory-retina-wizard script.

    Defaults to False (safe) if absent — older OS images that predate this
    script, or any inventory glitch, should never be treated as "definitely
    mid first-run wizard".
    """
    for attr in inventory.get("attributes", []):
        if attr.get("name") == "wizard_pending":
            return str(attr.get("value")).lower() == "true"
    return False


def parse_stable_version(name: str) -> tuple[int, ...] | None:
    """Parse semver from artifact name. Returns None for non-stable (rc, dev, etc.)."""
    match = re.search(r"v(\d+)\.(\d+)\.(\d+)$", name)
    if not match:
        return None
    return tuple(int(x) for x in match.groups())


def get_latest_stable_artifact() -> str | None:
    """Get latest stable OS artifact name for DEVICE_TYPE.

    Only considers stable releases matching vX.X.X — filters out rc, dev, beta, etc.
    """
    resp = requests.get(
        f"{MENDER_SERVER}/api/management/v1/deployments/artifacts",
        headers=HEADERS,
        timeout=30,
    )
    resp.raise_for_status()

    best_name = None
    best_version = (-1,)

    for artifact in resp.json():
        if DEVICE_TYPE not in artifact.get("device_types_compatible", []):
            continue
        name = artifact.get("name", "")
        version = parse_stable_version(name)
        if version and version > best_version:
            best_version = version
            best_name = name

    return best_name


def create_deployment(device_id: str, artifact_name: str) -> None:
    """Create a one-off deployment targeting a single device."""
    resp = requests.post(
        f"{MENDER_SERVER}/api/management/v1/deployments/deployments",
        headers=HEADERS,
        json={
            "name": f"onboard-{device_id[:8]}-{int(time.time())}",
            "artifact_name": artifact_name,
            "devices": [device_id],
        },
        timeout=30,
    )
    resp.raise_for_status()


# Mender keeps a device's last-known inventory until it's overwritten by a
# fresh submission. Right after a reflash, the device's auth/DBus stack can
# take 30-90s+ to settle (see real-world log: repeated "Unauthorized" inventory
# push failures before it finally succeeds), so the very first check after
# accepting a re-auth can race ahead of the device's own first post-reflash
# inventory submission and read stale data from the OLD install — which never
# had the wizard_pending attribute at all. Without a grace window, that one
# unlucky check permanently discards the device from the queue before its
# real inventory ever lands.
WIZARD_CHECK_GRACE_SECONDS = 300


def deploy_if_outdated(
    device_id: str,
    node_id: str | None,
    requires_wizard_check: bool = False,
    queued_at: float | None = None,
) -> bool:
    """Check device OS version and create deployment if outdated.

    requires_wizard_check is set for re-authenticated (reflashed) devices,
    where a new keypair on an already-"accepted" device is ambiguous: it
    could be a reflash going through first-run setup again, or it could be
    an already in-service node whose Mender key merely rotated. We only
    auto-deploy to the former, gated on the wizard_pending inventory
    attribute retina-gui's setup wizard reports (see
    mender-inventory-retina-wizard in owl-os).

    queued_at is when this device was first queued — used to give the gate a
    grace window (WIZARD_CHECK_GRACE_SECONDS) rather than a one-shot verdict,
    since the device's first post-reflash inventory submission can race ahead
    or behind node-infra's check.

    Returns True if handled (deployed, up-to-date, or correctly skipped).
    Returns False if inventory not ready yet (will retry next cycle).
    """
    label = node_id or device_id[:8]

    try:
        inventory = get_device_inventory(device_id)
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            print(f"  {label}: device not found (404), removing from queue", file=sys.stderr)
            return True  # Device decommissioned/removed — stop retrying
        print(f"  Could not get inventory for {label}: {e}", file=sys.stderr)
        return False
    except requests.RequestException as e:
        print(f"  Could not get inventory for {label}: {e}", file=sys.stderr)
        return False

    current = extract_artifact_name(inventory)
    if not current:
        print(f"  No artifact_name in inventory for {label} yet, will retry")
        return False

    if requires_wizard_check and not extract_wizard_pending(inventory):
        age = time.time() - queued_at if queued_at is not None else WIZARD_CHECK_GRACE_SECONDS
        if age < WIZARD_CHECK_GRACE_SECONDS:
            print(f"  {label}: wizard_pending not yet true (possibly stale inventory from "
                  f"before reflash), retrying — {WIZARD_CHECK_GRACE_SECONDS - age:.0f}s left in grace window")
            return False
        print(f"  {label}: re-authed but not running first-time wizard, skipping deployment")
        return True

    latest = get_latest_stable_artifact()
    if not latest:
        print(f"  No stable OS artifact found for {DEVICE_TYPE}", file=sys.stderr)
        return True  # Nothing we can do, don't keep retrying

    current_ver = parse_stable_version(current)
    latest_ver = parse_stable_version(latest)

    if current_ver and latest_ver and current_ver >= latest_ver:
        print(f"  {label} already up to date ({current})")
        return True

    try:
        create_deployment(device_id, latest)
        print(f"  Created deployment for {label}: {current} → {latest}")
    except requests.RequestException as e:
        print(f"  Error creating deployment for {label}: {e}", file=sys.stderr)

    return True


# --- Pending deploy queue ---
# Devices that were accepted but inventory wasn't ready yet.
# Persisted to disk so we retry across script invocations (runs every 30s via timer).


def load_pending_deploys() -> dict[str, dict]:
    """Load {device_id: {"node_id", "requires_wizard_check", "queued_at"}} map
    of devices awaiting deployment.

    Normalizes entries written by older versions of this script, which
    stored a bare node_id string instead of a dict (those were always
    freshly-pending devices, never re-auth, so requires_wizard_check=False
    is the correct backfill — queued_at doesn't matter for them since the
    grace window only applies when requires_wizard_check is True).
    """
    try:
        with open(PENDING_DEPLOY_FILE) as f:
            raw = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

    normalized = {}
    for device_id, value in raw.items():
        if isinstance(value, dict):
            value.setdefault("queued_at", time.time())
            normalized[device_id] = value
        else:
            normalized[device_id] = {
                "node_id": value,
                "requires_wizard_check": False,
                "queued_at": time.time(),
            }
    return normalized


def save_pending_deploys(pending: dict[str, dict]) -> None:
    """Save pending deploys to disk."""
    with open(PENDING_DEPLOY_FILE, "w") as f:
        json.dump(pending, f)


def main() -> int:
    if not MENDER_PAT:
        print("Error: MENDER_PAT environment variable not set", file=sys.stderr)
        return 1

    # --- Phase 1: Accept pending devices (new + reflashed) ---

    try:
        pending = get_pending_devices()
    except requests.RequestException as e:
        print(f"Error fetching pending devices: {e}", file=sys.stderr)
        return 1

    # Also check accepted devices for pending auth sets (reflashed nodes)
    reauth_device_ids = set()
    try:
        reauth = get_accepted_devices_with_pending_auth()
        if reauth:
            print(f"Found {len(reauth)} accepted device(s) with pending re-auth")
            reauth_device_ids = {d["id"] for d in reauth}
            pending.extend(reauth)
    except requests.RequestException as e:
        print(f"Error checking re-auth devices: {e}", file=sys.stderr)

    accepted = 0
    skipped = 0
    pending_deploys = load_pending_deploys()

    for device in pending:
        device_id = device["id"]
        node_id = get_node_id(device)

        # Optional filter by node_id prefix
        if NODE_ID_PREFIX and (not node_id or not node_id.startswith(NODE_ID_PREFIX)):
            print(f"Skipping {device_id} (node_id: {node_id})")
            skipped += 1
            continue

        no_deploy_reason = no_os_deployment_reason(device)
        for auth_set in device.get("auth_sets", []):
            if auth_set["status"] == "pending":
                try:
                    accept_auth_set(device_id, auth_set["id"])
                    print(f"Accepted {node_id or device_id}")
                    accepted += 1
                    # Queue for deployment check. Re-authed devices (reflashed,
                    # same node_id/new keypair) are queued too, but gated in
                    # deploy_if_outdated() on whether they're actually running
                    # the first-time wizard — see requires_wizard_check.
                    # Devices of another platform are never queued.
                    if no_deploy_reason:
                        print(f"  {node_id or device_id} accepted without an OS deployment: {no_deploy_reason}")
                    elif device_id not in pending_deploys:
                        pending_deploys[device_id] = {
                            "node_id": node_id,
                            "requires_wizard_check": device_id in reauth_device_ids,
                            "queued_at": time.time(),
                        }
                except requests.RequestException as e:
                    print(f"Error accepting {node_id or device_id}: {e}", file=sys.stderr)

    if not pending:
        print("No pending devices")

    if accepted:
        print(f"Accepted: {accepted}, skipped: {skipped}")

    # --- Phase 2: Deploy OS updates for queued devices ---

    if pending_deploys:
        print(f"Checking {len(pending_deploys)} device(s) for OS deployment...")
        done = []
        for device_id, info in list(pending_deploys.items()):
            node_id = info["node_id"]
            requires_wizard_check = info.get("requires_wizard_check", False)
            queued_at = info.get("queued_at")
            label = node_id or device_id[:8]

            # Validate device is still accepted — remove stale entries
            if not is_device_accepted(device_id):
                print(f"  {label}: no longer accepted on Mender, removing from queue")
                done.append(device_id)
                continue

            if deploy_if_outdated(device_id, node_id, requires_wizard_check, queued_at):
                done.append(device_id)

        for device_id in done:
            del pending_deploys[device_id]

    save_pending_deploys(pending_deploys)
    return 0


if __name__ == "__main__":
    sys.exit(main())
