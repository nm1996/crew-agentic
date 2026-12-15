"""`crew dashboard`: read-only JSON views and the local HTTP server (D31)."""

from __future__ import annotations

import http.client
import json
import threading
from collections.abc import Iterator

import pytest

from crew.dashboard import snapshot
from crew.dashboard.server import DashboardServer
from crew.domain.enums import Role, RunState
from crew.orchestrator.support import ACTIVITY_LOG


@pytest.fixture
def finished_run(make_orch, project):
    orch = make_orch()
    return orch.approve_plan(orch.start_run("Add a feature").id)


@pytest.fixture
def server(project) -> Iterator[DashboardServer]:
    srv = DashboardServer("127.0.0.1", 0, project.store, project.paths)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()


def get(srv: DashboardServer, path: str, host: str | None = None):
    port = srv.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{port}"})
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response, body


def test_run_detail_reflects_the_workflow(project, finished_run):
    detail = snapshot.run_detail(project.store, finished_run.id)
    assert detail["state"] == RunState.AWAITING_FINAL_APPROVAL
    assert detail["waiting_for_you"] and not detail["terminal"]
    assert detail["stages"][detail["stage"]] == "Accept"
    assert {t["key"] for t in detail["tasks"]} >= {"part-a", "part-b", "part-c"}
    part_c = next(t for t in detail["tasks"] if t["key"] == "part-c")
    assert part_c["dependencies"] == ["part-a"] and part_c["status"] == "COMPLETED"
    assert {"director", "implementer"} <= detail["roles"].keys()
    assert detail["roles"]["implementer"]["executions"] >= 3
    # Progress and summaries only: prompts and raw output stay out of the page.
    text = json.dumps(detail)
    assert '"prompt"' not in text and '"raw_output"' not in text


def test_failed_run_points_at_the_stage_it_stopped_in(project, make_orch, fake):
    def broken(_req):
        raise OSError("disk on fire")

    fake.on(Role.IMPLEMENTER, broken)
    orch = make_orch()
    run = orch.approve_plan(orch.start_run("x").id)
    assert run.state == RunState.FAILED
    detail = snapshot.run_detail(project.store, run.id)
    assert detail["terminal"]
    assert detail["stages"][detail["stage"]] == "Implement"


def test_activity_returns_complete_lines_from_an_offset(project, finished_run):
    path = project.paths.run_dir(finished_run.id) / ACTIVITY_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("one\ntwo\npart", encoding="utf-8")
    first = snapshot.activity(project.paths, finished_run.id)
    assert first["lines"] == ["one", "two"]
    with path.open("a", encoding="utf-8") as fh:
        fh.write("ial\nthree\n")
    second = snapshot.activity(project.paths, finished_run.id, first["offset"])
    assert second["lines"] == ["partial", "three"]
    # An offset past the end (log replaced) starts over instead of failing.
    assert snapshot.activity(project.paths, finished_run.id, 10**9)["lines"][0] == "one"


def test_activity_rejects_anything_but_a_run_id(project):
    with pytest.raises(ValueError):
        snapshot.activity(project.paths, "../../etc")


def test_server_serves_page_and_api(server, finished_run):
    response, body = get(server, "/")
    assert response.status == 200 and b"CREW dashboard" in body
    assert "default-src 'none'" in response.getheader("Content-Security-Policy")

    response, body = get(server, "/api/runs")
    runs = json.loads(body)["runs"]
    assert [r["id"] for r in runs] == [finished_run.id]

    response, body = get(server, f"/api/runs/{finished_run.id}")
    assert response.status == 200 and json.loads(body)["id"] == finished_run.id

    response, body = get(server, f"/api/runs/{finished_run.id}/activity?offset=x")
    assert response.status == 200 and "lines" in json.loads(body)


def test_server_refuses_foreign_hosts_bad_ids_and_unknown_runs(server):
    assert get(server, "/api/runs", host="evil.example")[0].status == 403
    assert get(server, "/api/runs/..%2F..%2Fetc/activity")[0].status == 400
    assert get(server, "/api/runs/20200101-000000-abcd")[0].status == 404
    assert get(server, "/nope")[0].status == 404


def test_server_has_no_way_to_change_a_run(server, finished_run, project):
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    conn.request("POST", f"/api/runs/{finished_run.id}", body=b"{}")
    assert conn.getresponse().status == 501
    conn.close()
    assert project.store.get_run(finished_run.id).state == RunState.AWAITING_FINAL_APPROVAL
