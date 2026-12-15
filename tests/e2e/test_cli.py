"""CLI behaviour: commands, output and exit codes (fake provider, no network)."""

import json
import re
from pathlib import Path

import pytest
from typer.testing import CliRunner

from crew import __version__
from crew.cli.app import app

runner = CliRunner()


@pytest.fixture
def in_repo(repo: Path, monkeypatch):
    monkeypatch.chdir(repo)
    return repo


def invoke(*args: str):
    return runner.invoke(app, list(args), catch_exceptions=False)


def run_id_from(output: str) -> str:
    match = re.search(r"Run (\d{8}-\d{6}-[0-9a-f]{4})", output)
    assert match, output
    return match.group(1)


def test_version():
    result = invoke("--version")
    assert result.exit_code == 0 and f"crew {__version__}" in result.output


def test_commands_before_init_exit_with_config_code(in_repo):
    result = invoke("status")
    assert result.exit_code == 2
    assert "crew init" in result.output


def test_full_cli_flow(in_repo):
    assert invoke("init", "--provider", "fake").exit_code == 0
    result = invoke("run", "Add a thing")
    assert result.exit_code == 0, result.output
    run_id = run_id_from(result.output)
    assert "AWAITING_PLAN_APPROVAL" in result.output

    assert "Create part A" in invoke("plan", run_id).output
    result = invoke("approve-plan", run_id)
    assert result.exit_code == 0 and "AWAITING_FINAL_APPROVAL" in result.output
    assert "part-c" in invoke("tasks", run_id).output

    shown = json.loads(invoke("show", run_id, "--json").output)
    assert shown["state"] == "AWAITING_FINAL_APPROVAL"
    assert "final-report.md" in shown["artifacts"]

    result = invoke("accept", run_id, "-m", "looks good")
    assert result.exit_code == 0 and "git merge --no-ff" in result.output
    assert run_id in invoke("history").output
    assert "COMPLETED" in invoke("status").output
    assert invoke("report", run_id, "--path").output.strip().endswith("final-report.md")


def test_logs_show_agent_activity(in_repo):
    invoke("init", "--provider", "fake")
    run_id = run_id_from(invoke("run", "x").output)
    invoke("approve-plan", run_id)
    result = invoke("logs", run_id)
    assert result.exit_code == 0
    assert "director: fake director working" in result.output
    assert "implementer[part-a]: fake implementer working" in result.output
    followed = invoke("logs", run_id, "--follow")  # stops at the final-approval gate
    assert followed.exit_code == 0 and "AWAITING_FINAL_APPROVAL" in followed.output
    assert invoke("logs", "nope").exit_code == 5


def interactive_run(answers: str):
    invoke("init", "--provider", "fake")
    result = runner.invoke(app, ["run", "Add a thing", "-i"], input=answers, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result


def test_interactive_run_asks_at_both_gates(in_repo):
    result = interactive_run("a\na\n")
    assert "Create part A" in result.output  # the plan was shown before the question
    assert "CREW report" in result.output  # the evidence was shown before the question
    assert "is COMPLETED" in result.output


def test_interactive_reject_records_the_reason(in_repo):
    result = interactive_run("r\ntoo broad\n")
    assert "is PLAN_REJECTED" in result.output
    assert "too broad" in invoke("show", run_id_from(result.output)).output


@pytest.mark.parametrize(
    ("answers", "state"),
    [
        ("\n", "AWAITING_PLAN_APPROVAL"),  # Enter means later: nothing approved by default
        ("", "AWAITING_PLAN_APPROVAL"),  # no input at all
        ("x\nl\n", "AWAITING_PLAN_APPROVAL"),
        ("a\nl\n", "AWAITING_FINAL_APPROVAL"),
    ],
)
def test_interactive_later_leaves_the_run_at_its_gate(in_repo, answers, state):
    result = interactive_run(answers)
    assert f"is {state}" in result.output


def test_wrong_gate_returns_transition_exit_code(in_repo):
    invoke("init", "--provider", "fake")
    run_id = run_id_from(invoke("run", "x").output)
    result = invoke("accept", run_id)
    assert result.exit_code == 4
    assert "expected AWAITING_FINAL_APPROVAL" in result.output


def test_unknown_run_returns_not_found(in_repo):
    invoke("init", "--provider", "fake")
    assert invoke("show", "nope").exit_code == 5


def test_configure_validates_before_writing(in_repo):
    invoke("init", "--provider", "fake")
    before = (in_repo / ".crew" / "config.yaml").read_text()
    result = invoke("configure", "execution.max_implementers=5")
    assert result.exit_code == 2
    assert (in_repo / ".crew" / "config.yaml").read_text() == before
    result = invoke("configure", "execution.max_implementers=1")
    assert result.exit_code == 0
    assert '"max_implementers": 1' in result.output


def test_doctor_exit_code_reflects_failures(in_repo):
    assert invoke("doctor").exit_code == 1  # not initialised
    invoke("init", "--provider", "fake")
    invoke("configure", "provider.claude_code.executable=no-such-claude")
    assert invoke("doctor").exit_code == 0  # fake provider: Claude CLI is only a warning


def test_history_never_truncates_run_ids(in_repo, monkeypatch):
    monkeypatch.setenv("COLUMNS", "60")  # narrow terminal
    invoke("init", "--provider", "fake")
    run_id = run_id_from(invoke("run", "a fairly long request " * 5).output)
    assert run_id in invoke("history").output


def test_request_from_a_file(in_repo):
    invoke("init", "--provider", "fake")
    spec = in_repo.parent / "request.md"
    spec.write_text("# Checkout\n\nAdd a checkout endpoint that creates an order from a cart.\n")
    result = invoke("run", "--file", str(spec), "keep it small")
    assert result.exit_code == 0, result.output
    run_id = run_id_from(result.output)
    shown = json.loads(invoke("show", run_id, "--json").output)
    assert shown["request"].startswith("# Checkout")
    assert "Additional instructions:\nkeep it small" in shown["request"]


def test_missing_request_file_is_a_clear_error(in_repo):
    invoke("init", "--provider", "fake")
    result = invoke("run", "--file", "nope.md")
    assert result.exit_code == 3 and "not found" in result.output


def test_dashboard_refuses_non_loopback_hosts(in_repo):
    assert invoke("init", "--provider", "fake").exit_code == 0
    result = invoke("dashboard", "--host", "0.0.0.0", "--no-open")
    assert result.exit_code == 2
    assert "only listens on this machine" in result.output
