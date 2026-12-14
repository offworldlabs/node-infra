"""One auto_accept pass against a fake Mender holding a single pending device."""

import json

import auto_accept

DEVICE = "0000aaaa-0000-4000-8000-000000000000"


def run_pass(monkeypatch, tmp_path, identity, artifact_name):
    """Run main() once. Returns the Mender calls it made and the queue it saved."""
    calls = []
    device = {"id": DEVICE, "identity_data": identity,
              "auth_sets": [{"id": "auth-1", "status": "pending", "identity_data": identity}]}
    inventory = {"attributes": [{"name": "artifact_name", "value": artifact_name}] if artifact_name else []}
    fakes = {
        "MENDER_PAT": "fake-token", "MENDER_SERVER": "https://mender.invalid", "NODE_ID_PREFIX": "ret",
        "DEVICE_TYPE": "pi5-v3-arm64", "PENDING_DEPLOY_FILE": str(tmp_path / "pending-deploys.json"),
        "get_pending_devices": lambda: [device],
        "get_accepted_devices_with_pending_auth": lambda: [],
        "accept_auth_set": lambda device_id, auth_set_id: calls.append(("accept", device_id, auth_set_id)),
        "is_device_accepted": lambda device_id: True,
        "get_device_inventory": lambda device_id: calls.append(("inventory", device_id)) or inventory,
        "get_latest_stable_artifact": lambda: "owl-os-pi5-v0.16.1",
        "create_deployment": lambda device_id, artifact: calls.append(("deploy", device_id, artifact)),
    }
    for name, value in fakes.items():
        monkeypatch.setattr(auto_accept, name, value)
    assert auto_accept.main() == 0
    return calls, json.loads((tmp_path / "pending-deploys.json").read_text())


def test_a_desktop_node_is_accepted_but_never_queued_for_an_os_deployment(monkeypatch, tmp_path):
    identity = {"node_id": "ret00000000", "device_type": "desktop-macos-arm64"}
    calls, queue = run_pass(monkeypatch, tmp_path, identity, artifact_name=None)
    assert calls == [("accept", DEVICE, "auth-1")]
    assert queue == {}


def test_a_node_with_no_device_type_is_queued_and_updated_in_the_same_pass(monkeypatch, tmp_path):
    calls, queue = run_pass(monkeypatch, tmp_path, {"node_id": "ret00000001"}, artifact_name="owl-os-pi5-v0.16.0")
    assert calls == [("accept", DEVICE, "auth-1"), ("inventory", DEVICE), ("deploy", DEVICE, "owl-os-pi5-v0.16.1")]
    assert queue == {}
