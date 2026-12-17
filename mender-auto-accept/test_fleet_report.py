"""Tests for the daily report of what Mender knows to retina-server.

Mender is a scripted stand-in throughout: these check what is asked of it and
how often, since the point of the script is to ask for little.
"""

import fleet_report as fr
import pytest


class Reply:
    def __init__(self, body=None, status=200, headers=None, text=""):
        self._body, self.status_code, self.headers, self.text = body, status, headers or {}, text

    def json(self):
        return self._body


class Scripted:
    """Answers each request from a table keyed on the path, and records it."""

    def __init__(self, table):
        self.table, self.asked = table, []

    def request(self, method, url, headers=None, timeout=None, params=None, json=None):
        path = url.split("/api/management/")[1]
        page = (params or json or {}).get("page", 1)
        self.asked.append((path, page))
        answer = self.table[path]
        if callable(answer):
            return answer(page)
        return Reply(answer if page == 1 else [])


def mender(table, **kw):
    return fr.Mender(session=Scripted(table), sleep=kw.get("sleep", lambda s: None))


def state(complete=False):
    return {"complete": complete, "done": [], "counted": {}, "open": {}, "devices": {}}


def deployment(dep_id, status="finished", artifact="owl-os-pi5-v0.20.0"):
    return {"id": dep_id, "name": f"All devices - {artifact}", "artifact_name": artifact, "status": status}


def part(device_id, status, finished="2026-11-29T17:45:26Z"):
    return {"id": device_id, "status": status, "created": "2026-11-29T17:00:00Z",
            "finished": finished if status in fr.FINAL else None}


def no_reason(*_):
    return "the artifact never finished downloading"


INVENTORY = {
    "id": "dev-a",
    "updated_ts": "2026-12-14T12:30:00Z",
    "attributes": [
        {"scope": "identity", "name": "node_id", "value": "ret0123abcd"},
        {"scope": "identity", "name": "status", "value": "accepted"},
        {"scope": "system", "name": "created_ts", "value": "2026-02-03T20:08:06.63Z"},
        {"scope": "system", "name": "check_in_time", "value": "2026-12-14T12:40:50.641Z"},
        {"scope": "inventory", "name": fr.OS_ATTR, "value": "v0.20.0"},
        {"scope": "inventory", "name": fr.STACK_ATTR, "value": "retina-node-v0.4.9.0"},
        {"scope": "inventory", "name": "artifact_name", "value": "owl-os-pi5-v0.20.0"},
        {"scope": "inventory", "name": "device_type", "value": "pi5-v3-arm64"},
        {"scope": "inventory", "name": "mender_client_version", "value": "5.1.0"},
        {"scope": "inventory", "name": "kernel", "value": "Linux version 6.12.62+rpt-rpi-2712 (gcc)"},
        {"scope": "inventory", "name": "interval-update-poll-seconds", "value": "60"},
        {"scope": "inventory", "name": "interval-inventory-poll-seconds", "value": "600"},
        {"scope": "inventory", "name": "update_modules", "value": ["a", "b"]},
    ],
}


def test_describe_reads_the_per_type_versions_and_the_poll_intervals():
    assert fr.describe(INVENTORY) == {
        "mender_device_id": "dev-a",
        "node_id": "ret0123abcd",
        "status": "accepted",
        "created_at": "2026-02-03T20:08:06.63Z",
        "last_checkin_at": "2026-12-14T12:40:50.641Z",
        "inventory_updated_at": "2026-12-14T12:30:00Z",
        "os_version": "v0.20.0",
        "retina_node": "retina-node-v0.4.9.0",
        "artifact_name": "owl-os-pi5-v0.20.0",
        "device_type": "pi5-v3-arm64",
        "mender_client": "5.1.0",
        "kernel": "6.12.62+rpt-rpi-2712",
        "update_poll_s": 60,
        "inventory_poll_s": 600,
    }


def test_describe_leaves_unknown_what_mender_does_not_hold():
    bare = fr.describe({"id": "dev-b", "attributes": [{"scope": "identity", "name": "status", "value": "pending"}]})
    assert bare["status"] == "pending"
    assert [k for k, v in bare.items() if v is None] == [k for k in bare if k not in ("mender_device_id", "status")]


def test_a_finished_deployment_is_counted_once_and_remembered_as_done():
    s = state()
    dep = deployment("d1")
    entries = [part("dev-a", "success"), part("dev-b", "failure")]
    assert fr.take(s, dep, entries, no_reason) == []
    assert s["devices"]["dev-a"] == {
        "total": 1, "failed": 0, "failure": None,
        "last": {"name": dep["name"], "artifact": "owl-os-pi5-v0.20.0", "status": "success",
                 "finished_at": "2026-11-29T17:45:26Z"},
    }
    assert s["devices"]["dev-b"]["failed"] == 1
    assert s["devices"]["dev-b"]["failure"] == {
        "name": dep["name"], "artifact": "owl-os-pi5-v0.20.0", "finished_at": "2026-11-29T17:45:26Z",
        "reason": "the artifact never finished downloading",
    }
    assert "d1" in s["done"] and "d1" not in s["counted"]


def test_an_open_deployment_counts_each_device_when_it_finishes_and_not_again():
    s = state()
    dep = deployment("d2", status="inprogress")
    first = fr.take(s, dep, [part("dev-a", "success"), part("dev-b", "downloading")], no_reason)
    assert first == [("dev-b", {"name": dep["name"], "artifact": dep["artifact_name"], "status": "downloading"})]
    assert s["counted"] == {"d2": ["dev-a"]} and s["done"] == []

    second = fr.take(s, dep, [part("dev-a", "success"), part("dev-b", "failure")], no_reason)
    assert second == []
    assert (s["devices"]["dev-a"]["total"], s["devices"]["dev-b"]["total"]) == (1, 1)
    assert s["counted"] == {"d2": ["dev-a", "dev-b"]}


def test_the_last_update_and_the_last_failure_are_the_latest_by_time():
    s = state()
    fr.take(s, deployment("new", artifact="retina-node-v0.4.9.0"),
            [part("dev-a", "success", "2026-11-29T18:00:00Z")], no_reason)
    fr.take(s, deployment("old", artifact="retina-node-v0.4.3.0"),
            [part("dev-a", "failure", "2026-08-10T09:00:00Z")], no_reason)
    tally = s["devices"]["dev-a"]
    assert (tally["total"], tally["failed"]) == (2, 1)
    assert tally["last"]["artifact"] == "retina-node-v0.4.9.0"
    assert tally["failure"]["artifact"] == "retina-node-v0.4.3.0"


def test_a_daily_run_reads_only_what_is_new_or_still_open():
    """Deployments are read by deployment, and a finished one is never read twice."""
    s = state()
    s["done"] = ["old1", "old2"]
    s["counted"] = {"open-for-months": ["dev-a"]}
    table = {
        "v1/deployments/deployments": [deployment("new"), deployment("old1"), deployment("old2")],
        "v1/deployments/deployments/new/devices/list": [part("dev-a", "success")],
        "v1/deployments/deployments/open-for-months": deployment("open-for-months", status="inprogress"),
        "v1/deployments/deployments/open-for-months/devices/list": [part("dev-a", "success"), part("dev-b", "pending")],
    }
    m = mender(table)
    table["v1/deployments/deployments/open-for-months"] = lambda page: Reply(deployment("open-for-months", "inprogress"))

    open_parts = fr.read_deployments(m, s, no_reason)

    assert [path for path, _ in m.session.asked] == [
        "v1/deployments/deployments",
        "v1/deployments/deployments/new/devices/list",
        "v1/deployments/deployments/open-for-months",
        "v1/deployments/deployments/open-for-months/devices/list",
    ]
    assert list(open_parts) == ["dev-b"]
    assert s["done"] == ["old1", "old2", "new"]
    # dev-a was counted in the open one on an earlier day, and is not again.
    assert s["devices"]["dev-a"]["total"] == 1


def test_an_open_deployment_whose_counts_have_not_moved_is_not_read_again():
    """Its device list is as long as the fleet; this is what keeps a daily run small."""
    s = state()
    counts = {"success": 1, "pending": 1}
    still = {**deployment("open", status="inprogress"), "statistics": {"status": counts}}
    table = {
        "v1/deployments/deployments": [still],
        "v1/deployments/deployments/open/devices/list": [part("dev-a", "success"), part("dev-b", "pending")],
    }
    first = fr.read_deployments(mender(table), s, no_reason)
    again = mender(table)
    second = fr.read_deployments(again, s, no_reason)

    assert again.session.asked == [("v1/deployments/deployments", 1)]
    assert second == first == {"dev-b": [{"name": still["name"], "artifact": still["artifact_name"], "status": "pending"}]}
    assert s["devices"]["dev-a"]["total"] == 1


def test_an_open_deployment_is_read_again_once_its_counts_move():
    s = state()
    dep = {**deployment("open", status="inprogress"), "statistics": {"status": {"success": 1, "pending": 1}}}
    table = {
        "v1/deployments/deployments": [dep],
        "v1/deployments/deployments/open/devices/list": [part("dev-a", "success"), part("dev-b", "pending")],
    }
    fr.read_deployments(mender(table), s, no_reason)
    table["v1/deployments/deployments"] = [{**dep, "statistics": {"status": {"success": 2}}}]
    table["v1/deployments/deployments/open/devices/list"] = [part("dev-a", "success"), part("dev-b", "success")]
    m = mender(table)

    assert fr.read_deployments(m, s, no_reason) == {}
    assert ("v1/deployments/deployments/open/devices/list", 1) in m.session.asked
    assert (s["devices"]["dev-a"]["total"], s["devices"]["dev-b"]["total"]) == (1, 1)


def test_an_open_deployment_that_finishes_is_read_whatever_its_counts_say():
    s = state()
    counts = {"statistics": {"status": {"success": 1, "noartifact": 1}}}
    table = {
        "v1/deployments/deployments": [{**deployment("open", status="inprogress"), **counts}],
        "v1/deployments/deployments/open/devices/list": [part("dev-a", "success"), part("dev-b", "noartifact")],
    }
    fr.read_deployments(mender(table), s, no_reason)
    table["v1/deployments/deployments"] = [{**deployment("open", status="finished"), **counts}]
    fr.read_deployments(mender(table), s, no_reason)

    assert s["done"] == ["open"] and s["open"] == {} and s["counted"] == {}


def test_a_reply_without_counts_has_its_list_read_every_run():
    s = state()
    table = {
        "v1/deployments/deployments": [deployment("open", status="inprogress")],
        "v1/deployments/deployments/open/devices/list": [part("dev-b", "pending")],
    }
    fr.read_deployments(mender(table), s, no_reason)
    m = mender(table)
    fr.read_deployments(m, s, no_reason)
    assert ("v1/deployments/deployments/open/devices/list", 1) in m.session.asked


def test_the_list_is_left_at_the_first_page_with_nothing_new():
    s = state(complete=True)
    s["done"] = [f"d{i}" for i in range(40)]
    pages = {1: [deployment(f"d{i}") for i in range(20)], 2: [deployment(f"d{i}") for i in range(20, 40)]}
    m = mender({"v1/deployments/deployments": lambda page: Reply(pages.get(page, []))})
    fr.read_deployments(m, s, no_reason)
    assert m.session.asked == [("v1/deployments/deployments", 1)]


def history(n):
    """n finished deployments, newest first, one device each, as Mender pages them."""
    deps = [deployment(f"d{i:03}") for i in range(n)]
    table = {"v1/deployments/deployments": lambda page: Reply(deps[(page - 1) * 20: page * 20])}
    for dep in deps:
        table[f"v1/deployments/deployments/{dep['id']}/devices/list"] = [part("dev-a", "success")]
    return table


def test_a_first_run_cut_short_is_finished_by_the_next_and_not_taken_for_complete(monkeypatch):
    """A page with nothing new only means the rest is read once a run has reached
    the end of the list. Before that, the older pages have never been read."""
    s, table = state(), history(100)
    monkeypatch.setattr(fr, "MAX_CALLS", 50)
    with pytest.raises(fr.Stopped, match="budget"):
        fr.read_deployments(mender(table), s, no_reason)
    assert 20 < len(s["done"]) < 100 and s["complete"] is False
    cut_short_at = len(s["done"])

    # The next run: page one is all done already, and it must not stop there.
    monkeypatch.setattr(fr, "MAX_CALLS", 2000)
    second = mender(table)
    fr.read_deployments(second, s, no_reason)
    assert len(s["done"]) == 100 and s["complete"] is True
    assert s["devices"]["dev-a"]["total"] == 100
    assert ("v1/deployments/deployments", 5) in second.session.asked
    # It read only what the first had not: one request each, plus the list.
    lists = [path for path, _ in second.session.asked if path.endswith("devices/list")]
    assert len(lists) == 100 - cut_short_at

    # Caught up, a quiet day is the first page and no more.
    third = mender(table)
    fr.read_deployments(third, s, no_reason)
    assert third.session.asked == [("v1/deployments/deployments", 1)]
    assert s["devices"]["dev-a"]["total"] == 100


def test_a_run_cut_short_after_catching_up_pages_the_whole_list_next_time(monkeypatch):
    s, table = state(complete=True), history(40)
    s["done"] = [f"d{i:03}" for i in range(20, 40)]
    monkeypatch.setattr(fr, "MAX_CALLS", 5)
    with pytest.raises(fr.Stopped):
        fr.read_deployments(mender(table), s, no_reason)
    assert s["complete"] is False

    monkeypatch.setattr(fr, "MAX_CALLS", 2000)
    fr.read_deployments(mender(table), s, no_reason)
    assert len(s["done"]) == 40 and s["complete"] is True


def test_a_state_file_from_before_runs_were_marked_complete_is_read_to_the_end(monkeypatch, tmp_path):
    """An older file has no such mark, and may be from a run cut short."""
    old = tmp_path / "state.json"
    old.write_text('{"done": ["d000"], "counted": {}, "open": {}, "devices": {}}')
    monkeypatch.setattr(fr, "STATE_FILE", str(old))
    loaded = fr.load_state()
    assert loaded["complete"] is False and loaded["done"] == ["d000"]

    fr.save_state({**loaded, "complete": True})
    assert fr.load_state()["complete"] is True


def test_a_failure_with_no_log_is_counted_with_a_reason_and_does_not_stop_the_run():
    s = state()
    table = {
        "v1/deployments/deployments": [deployment("a"), deployment("b")],
        "v1/deployments/deployments/a/devices/list": [part("dev-a", "failure")],
        "v1/deployments/deployments/a/devices/dev-a/log": lambda page: Reply(status=404),
        "v1/deployments/deployments/b/devices/list": [part("dev-a", "success", "2026-12-01T00:00:00Z")],
    }
    m = mender(table)
    fr.read_deployments(m, s, fr.failure_reason(m))

    assert s["done"] == ["a", "b"] and s["complete"] is True
    assert s["devices"]["dev-a"]["failed"] == 1
    assert s["devices"]["dev-a"]["failure"]["reason"] == "could not read the deployment log"

    # And the day after, nothing is stuck on it.
    again = mender(table)
    fr.read_deployments(again, s, fr.failure_reason(again))
    assert again.session.asked == [("v1/deployments/deployments", 1)]


def test_a_log_that_fails_any_other_way_still_stops_the_run():
    s = state()
    table = {
        "v1/deployments/deployments": [deployment("a")],
        "v1/deployments/deployments/a/devices/list": [part("dev-a", "failure")],
        "v1/deployments/deployments/a/devices/dev-a/log": lambda page: Reply(status=500),
    }
    m = mender(table)
    with pytest.raises(fr.Stopped, match="HTTP 500"):
        fr.read_deployments(m, s, fr.failure_reason(m))
    assert s["done"] == [] and s["devices"] == {}


def test_an_open_deployment_deleted_from_mender_is_let_go_and_what_it_counted_stands():
    s = state(complete=True)
    s["counted"] = {"gone": ["dev-a"]}
    s["open"] = {"gone": {"counts": {"pending": 1}, "parts": []}}
    s["devices"] = {"dev-a": {"total": 1, "failed": 0, "last": None, "failure": None}}
    table = {
        "v1/deployments/deployments": [],
        "v1/deployments/deployments/gone": lambda page: Reply(status=404),
    }
    fr.read_deployments(mender(table), s, no_reason)

    assert s["counted"] == {} and s["open"] == {} and s["done"] == ["gone"]
    assert s["devices"]["dev-a"]["total"] == 1 and s["complete"] is True
    again = mender(table)
    fr.read_deployments(again, s, no_reason)
    assert again.session.asked == [("v1/deployments/deployments", 1)]


def test_a_429_is_waited_out_for_as_long_as_it_asks():
    waits = []
    answers = iter([Reply(status=429, headers={"Retry-After": "7"}), Reply([{"id": "x"}])])
    m = mender({"v1/deployments/deployments": lambda page: next(answers)}, sleep=waits.append)
    assert m.request("GET", "v1/deployments/deployments").json() == [{"id": "x"}]
    assert waits == [7.0, fr.PACE_SECONDS]


def test_a_429_that_does_not_clear_stops_the_run():
    m = mender({"v1/deployments/deployments": lambda page: Reply(status=429)})
    with pytest.raises(fr.Stopped, match="still rate limited"):
        m.request("GET", "v1/deployments/deployments")
    assert m.calls == fr.MAX_429_RETRIES + 1


@pytest.mark.parametrize(("header", "wait"), [("5", 5.0), (None, 30.0), ("soon", 30.0), ("0", 1.0), ("9999", 300.0)])
def test_retry_after_is_kept_within_reason(header, wait):
    assert fr.retry_after(header) == wait


def test_the_run_stops_at_its_budget_and_keeps_what_it_finished(monkeypatch):
    monkeypatch.setattr(fr, "MAX_CALLS", 3)
    s = state()
    table = {"v1/deployments/deployments": [deployment("a"), deployment("b"), deployment("c")]}
    for dep_id in "abc":
        table[f"v1/deployments/deployments/{dep_id}/devices/list"] = [part("dev-a", "success")]
    with pytest.raises(fr.Stopped, match="budget of 3"):
        fr.read_deployments(mender(table), s, no_reason)
    assert s["done"] == ["a", "b"]
    assert s["devices"]["dev-a"]["total"] == 2


def test_an_error_from_mender_stops_the_run_and_remembers_nothing_half_read():
    s = state()
    table = {
        "v1/deployments/deployments": [deployment("a")],
        "v1/deployments/deployments/a/devices/list": lambda page: Reply(status=500),
    }
    with pytest.raises(fr.Stopped, match="HTTP 500"):
        fr.read_deployments(mender(table), s, no_reason)
    assert s == state()


def test_requests_are_paced():
    waits = []
    m = mender({"v1/deployments/deployments": []}, sleep=waits.append)
    for _ in range(3):
        m.request("GET", "v1/deployments/deployments")
    assert waits == [fr.PACE_SECONDS, fr.PACE_SECONDS]


def test_a_device_carries_its_deployments_only_from_a_complete_reading():
    device = {"mender_device_id": "dev-a", "os_version": "v0.20.0"}
    tally = {"total": 3, "failed": 1, "last": {"artifact": "x"}, "failure": {"artifact": "y"}}
    open_parts = [{"name": "n", "artifact": "z", "status": "pending"}]
    assert fr.with_deployments(device, tally, open_parts, complete=False) == device
    full = fr.with_deployments(device, tally, open_parts, complete=True)
    assert (full["deployments_total"], full["deployments_failed"]) == (4, 1)
    assert full["open_deployments"] == open_parts
    none = fr.with_deployments(device, None, None, complete=True)
    assert (none["deployments_total"], none["deployments_failed"], none["last_deployment"]) == (0, 0, None)


def test_post_sends_batches_of_at_most_250_with_the_token(monkeypatch):
    monkeypatch.setattr(fr, "REPORT_URLS", ["https://a.example/api/internal/fleet/mender"])
    monkeypatch.setattr(fr, "REPORT_TOKEN", "t" * 40)
    sent = []

    class Session:
        def post(self, url, json=None, timeout=None, headers=None):
            sent.append((url, len(json["devices"]), headers["Authorization"], json["generated_at"]))
            return Reply({"stored": len(json["devices"]), "unchanged": 0, "rejected": []})

    devices = [{"mender_device_id": f"d{i}"} for i in range(1201)]
    assert fr.post(devices, "2026-12-14T20:00:00Z", session=Session()) is True
    assert [n for _, n, _, _ in sent] == [250, 250, 250, 250, 201]
    assert {auth for _, _, auth, _ in sent} == {"Bearer " + "t" * 40}


def test_post_says_so_when_a_server_refuses(monkeypatch):
    monkeypatch.setattr(fr, "REPORT_URLS", ["https://a.example/x"])

    class Session:
        def post(self, *a, **k):
            return Reply(status=401, text="unauthorized")

    assert fr.post([{"mender_device_id": "d"}], "2026-12-14T20:00:00Z", session=Session()) is False
