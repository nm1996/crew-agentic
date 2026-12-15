"""Read-only JSON views of runs for the dashboard (D31).

Everything here reads the store and the run directory; nothing changes state.
Prompts, raw outputs and command output are left out: the dashboard shows
progress and evidence summaries, and `crew show` / the report hold the rest.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from crew.config.loader import ProjectPaths
from crew.domain.enums import GATE_STATES, TERMINAL_STATES, RunState
from crew.orchestrator.support import ACTIVITY_LOG
from crew.persistence.models import Run
from crew.persistence.store import Store

RUN_ID_PATTERN = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{4}$")

# The order the dashboard draws the workflow in.
STAGES: tuple[tuple[str, tuple[RunState, ...]], ...] = (
    ("Plan", (RunState.CREATED, RunState.ANALYZING, RunState.PLANNING)),
    ("Approve plan", (RunState.AWAITING_PLAN_APPROVAL,)),
    ("Implement", (RunState.IMPLEMENTING,)),
    ("Integrate", (RunState.INTEGRATING,)),
    ("Review", (RunState.REVIEWING, RunState.CHANGES_REQUESTED)),
    ("Evaluate", (RunState.EXTERNAL_EVALUATION,)),
    ("Accept", (RunState.AWAITING_FINAL_APPROVAL,)),
    ("Done", (RunState.COMPLETED,)),
)

ACTIVITY_CHUNK_BYTES = 64 * 1024


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def stage_index(state: str) -> int:
    """Index into :data:`STAGES` of the stage a run is in (or stopped in)."""
    for index, (_, states) in enumerate(STAGES):
        if state in states:
            return index
    return -1


def _summary(store: Store, run: Run) -> dict[str, Any]:
    state = RunState(run.state)
    stopped_in = run.failed_state if state is RunState.FAILED else None
    return {
        "id": run.id,
        "request": run.request,
        "state": run.state,
        "stage": stage_index(stopped_in or run.state),
        "terminal": state in TERMINAL_STATES,
        "waiting_for_you": state in GATE_STATES,
        "provider": run.provider,
        "cost_usd": round(store.run_cost(run.id), 4),
        "created_at": _iso(run.created_at),
        "updated_at": _iso(run.updated_at),
    }


def list_runs(store: Store, limit: int = 30) -> list[dict[str, Any]]:
    return [_summary(store, run) for run in store.list_runs(limit)]


def run_detail(store: Store, run_id: str) -> dict[str, Any]:
    run = store.get_run(run_id)
    detail = _summary(store, run)
    executions = store.executions(run_id)
    tasks = store.tasks(run_id)
    execution_by_id = {e.id: e for e in executions}

    by_role: dict[str, dict[str, Any]] = {}
    for e in executions:
        role = by_role.setdefault(
            e.role, {"executions": 0, "running": 0, "cost_usd": 0.0, "providers": []}
        )
        if e.provider not in role["providers"]:
            role["providers"].append(e.provider)
        role["executions"] += 1
        role["running"] += e.status == "RUNNING"
        role["cost_usd"] = round(role["cost_usd"] + (e.cost_usd or 0.0), 4)

    detail.update(
        {
            "stages": [name for name, _ in STAGES],
            "base_branch": run.base_branch,
            "integration_branch": run.integration_branch,
            "correction_cycle": run.correction_cycle,
            "failure_reason": run.failure_reason,
            "failed_state": run.failed_state,
            "cancel_requested": run.cancel_requested,
            "pull_request_url": run.pull_request_url,
            "tasks": [
                {
                    "key": t.key,
                    "title": t.title,
                    "kind": t.kind,
                    "cycle": t.cycle,
                    "status": t.status,
                    "dependencies": t.dependencies,
                    "attempt": t.attempt,
                    "commit": (t.commit_sha or "")[:10] or None,
                    "changed_files": t.changed_files,
                    "model": getattr(execution_by_id.get(t.execution_id or ""), "model", None),
                    "started_at": _iso(t.started_at),
                    "finished_at": _iso(t.finished_at),
                }
                for t in tasks
            ],
            "roles": by_role,
            "executions": [
                {
                    "id": e.id,
                    "role": e.role,
                    "provider": e.provider,
                    "status": e.status,
                    "cycle": e.cycle,
                    "model": e.model,
                    "cost_usd": e.cost_usd,
                    "duration_seconds": e.duration_seconds,
                    "started_at": _iso(e.started_at),
                }
                for e in executions
            ],
            "events": [
                {
                    "at": _iso(e.at),
                    "type": e.type,
                    "from": e.from_state,
                    "to": e.to_state,
                    "task": e.task_key,
                    "message": e.message,
                }
                for e in store.events(run_id)
            ],
            "approvals": [
                {"kind": a.kind, "decision": a.decision, "at": _iso(a.decided_at)}
                for a in store.approvals(run_id)
            ],
            "verification": [
                {
                    "argv": json.loads(c.argv_json),
                    "exit_code": c.exit_code,
                    "timed_out": c.timed_out,
                }
                for c in store.commands(run_id, purpose="verification")
            ],
        }
    )
    return detail


def activity(paths: ProjectPaths, run_id: str, offset: int = 0) -> dict[str, Any]:
    """Complete lines of the run's activity log from byte ``offset``.

    Returns the new offset so the page can poll for what was appended since. A
    partial last line stays unread until it is complete.
    """
    if not RUN_ID_PATTERN.match(run_id):
        raise ValueError(f"not a run id: {run_id!r}")
    path = paths.run_dir(run_id) / ACTIVITY_LOG
    if not path.is_file():
        return {"offset": 0, "lines": []}
    size = path.stat().st_size
    if offset < 0 or offset > size:
        offset = 0  # log was rotated or the page sent nonsense: start over
    with path.open("rb") as fh:
        fh.seek(offset)
        data = fh.read(ACTIVITY_CHUNK_BYTES)
    end = data.rfind(b"\n")
    if end < 0:
        return {"offset": offset, "lines": []}
    complete = data[: end + 1]
    lines = complete.decode("utf-8", errors="replace").splitlines()
    return {"offset": offset + len(complete), "lines": lines}
