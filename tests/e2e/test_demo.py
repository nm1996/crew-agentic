"""`crew demo`: the scripted run goes through every stage, with the gates left to the user."""

from __future__ import annotations

import pytest

from crew.application.demo import create_demo_project
from crew.application.project import make_orchestrator
from crew.domain.enums import RunState
from crew.domain.errors import PreconditionError
from crew.providers.demo import DEMO_REQUEST


def test_demo_run_needs_a_correction_and_then_passes(tmp_path):
    project = create_demo_project(tmp_path / "demo", mixed=True, speed=100)
    orch = make_orchestrator(project)

    run = orch.start_run(DEMO_REQUEST)
    assert run.state == RunState.AWAITING_PLAN_APPROVAL  # the user approves, not the demo

    run = orch.approve_plan(run.id)
    assert run.state == RunState.AWAITING_FINAL_APPROVAL
    assert run.correction_cycle == 1  # the Reviewer caught the division bug

    exits = [c.exit_code for c in project.store.commands(run.id, purpose="verification")]
    assert exits[0] != 0 and exits[-1] == 0  # tests failed, then passed after the fix

    providers = {(e.role, e.provider) for e in project.store.executions(run.id)}
    assert ("implementer", "codex (demo)") in providers
    assert ("reviewer", "gemini (demo)") in providers
    assert project.store.get_run(run.id).provider == "demo (mixed)"

    run = orch.accept(run.id)
    assert run.state == RunState.COMPLETED


def test_demo_refuses_a_directory_that_is_not_empty(tmp_path):
    (tmp_path / "keep.txt").write_text("mine")
    with pytest.raises(PreconditionError):
        create_demo_project(tmp_path, mixed=False, speed=100)
    assert (tmp_path / "keep.txt").read_text() == "mine"
