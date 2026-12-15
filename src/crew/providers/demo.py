"""Scripted agents for `crew demo` (D33): a realistic run with no network and no API keys.

The Director plans two waves of tasks for the demo calculator project; the
Implementers write real code into their worktrees, including one bug that the
verification tests catch; the Reviewer blocks on it, a correction fixes it and
the Evaluator accepts. Every agent works at human-watchable speed and reports
tool-use lines, so `crew dashboard` and `crew logs -f` show a live run.

The agents are simulations and are labelled so everywhere: with ``mixed`` the
roles are shown as "claude (demo)", "codex (demo)" and "gemini (demo)".
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from crew.config.schema import FakeSettings
from crew.domain.enums import Role
from crew.providers.base import AgentProvider, AgentRequest, AgentResult, ProcessStarted, Progress
from crew.providers.router import RoleRouter

DEMO_REQUEST = "Add multiply and divide to the calculator, with a command-line interface and tests"

# Seconds of simulated work per role at speed 1, and the cost each execution reports.
WORK = {Role.DIRECTOR: 9.0, Role.IMPLEMENTER: 12.0, Role.REVIEWER: 8.0, Role.EVALUATOR: 6.0}
COST = {Role.DIRECTOR: 0.42, Role.IMPLEMENTER: 0.37, Role.REVIEWER: 0.21, Role.EVALUATOR: 0.12}
MIXED_LABELS = {
    Role.DIRECTOR: "claude (demo)",
    Role.IMPLEMENTER: "codex (demo)",
    Role.REVIEWER: "gemini (demo)",
    Role.EVALUATOR: "claude (demo)",
}

OPS_BUGGY = '''"""Multiplication and division."""


def multiply(a: float, b: float) -> float:
    return a * b


def divide(a: float, b: float) -> float:
    return a / b
'''

OPS_FIXED = '''"""Multiplication and division."""


def multiply(a: float, b: float) -> float:
    return a * b


def divide(a: float, b: float) -> float:
    if b == 0:
        raise ValueError("cannot divide by zero")
    return a / b
'''

CLI = '''"""Command line: python -m calc.cli 6 x 7"""

import sys

from calc.core import add, subtract
from calc.ops import divide, multiply

OPERATIONS = {"+": add, "-": subtract, "x": multiply, "/": divide}


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[1] not in OPERATIONS:
        print("usage: python -m calc.cli A (+|-|x|/) B", file=sys.stderr)
        return 2
    try:
        print(OPERATIONS[argv[1]](float(argv[0]), float(argv[2])))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
'''

TESTS = """import unittest

from calc.cli import main
from calc.ops import divide, multiply


class OpsTest(unittest.TestCase):
    def test_multiply(self):
        self.assertEqual(multiply(6, 7), 42)

    def test_divide(self):
        self.assertEqual(divide(1, 4), 0.25)

    def test_divide_by_zero_is_a_clear_error(self):
        with self.assertRaises(ValueError):
            divide(1, 0)

    def test_cli(self):
        self.assertEqual(main(["6", "x", "7"]), 0)
        self.assertEqual(main(["1", "?", "2"]), 2)
"""

README_USAGE = """
## Usage

```bash
python -m calc.cli 6 x 7     # 42.0
python -m calc.cli 1 / 0     # error: cannot divide by zero
```
"""


def _task(key: str, title: str, deps: list[str], files: list[str], what: str) -> dict[str, Any]:
    return {
        "id": key,
        "title": title,
        "description": what,
        "rationale": "Keeps each change small and reviewable",
        "dependencies": deps,
        "acceptance_criteria": [what],
        "expected_files": files,
    }


def director(request: AgentRequest) -> dict[str, Any]:
    return {
        "understanding": "Extend the calculator with multiply/divide, a CLI and tests.",
        "assumptions": ["Standard library only; tests use unittest."],
        "open_questions": [],
        "approach": "Operations and docs first, then the CLI and the tests on top of them.",
        "scope": ["calc/ops.py", "calc/cli.py", "tests/test_ops.py", "README.md"],
        "non_goals": ["Packaging", "Floating-point formatting"],
        "tasks": [
            _task("ops", "Add multiply and divide", [], ["calc/ops.py"], "calc.ops exists"),
            _task("docs", "Document the CLI", [], ["README.md"], "README shows usage"),
            _task("cli", "Command-line interface", ["ops"], ["calc/cli.py"], "6 x 7 prints 42"),
            _task("tests", "Tests for ops and CLI", ["ops"], ["tests/test_ops.py"], "tests pass"),
        ],
        "risks": ["Division by zero must fail clearly"],
        "verification_strategy": "python -m unittest",
        "project_notes": ["Demo project created by `crew demo`."],
    }


def implementer(request: AgentRequest) -> dict[str, Any]:
    key = request.task_key or ""
    cwd = request.cwd
    if key == "ops":
        changed = {"calc/ops.py": OPS_BUGGY}
    elif key == "cli":
        changed = {"calc/cli.py": CLI}
    elif key == "tests":
        changed = {"tests/test_ops.py": TESTS}
    elif key == "docs":
        readme = cwd / "README.md"
        current = readme.read_text("utf-8") if readme.is_file() else "# calc\n"
        changed = {"README.md": current.rstrip("\n") + "\n" + README_USAGE}
    else:  # correction task: fix what the Reviewer found
        changed = {"calc/ops.py": OPS_FIXED}
    for name, text in changed.items():
        path = cwd / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return {
        "summary": f"Wrote {', '.join(changed)}",
        "changed_files": list(changed),
        "tests_changed": [n for n in changed if n.startswith("tests/")],
        "verification": [],
        "limitations": ["Simulated agent (crew demo)."],
    }


def reviewer(request: AgentRequest) -> dict[str, Any]:
    ops = request.cwd / "calc" / "ops.py"
    if ops.is_file() and "ValueError" not in ops.read_text("utf-8"):
        return {
            "assessment": "The division by zero test fails: divide() raises ZeroDivisionError.",
            "findings": [
                {
                    "severity": "HIGH",
                    "category": "correctness",
                    "title": "divide(1, 0) raises ZeroDivisionError",
                    "file": "calc/ops.py",
                    "line_start": 8,
                    "line_end": 9,
                    "explanation": "The tests and the CLI expect ValueError for a zero divisor.",
                    "evidence": "test_divide_by_zero_is_a_clear_error fails",
                    "recommendation": "Raise ValueError('cannot divide by zero') when b == 0.",
                    "blocking": True,
                }
            ],
            "checks_run": ["python -m unittest"],
        }
    return {
        "assessment": "Operations, CLI and tests look correct; all tests pass.",
        "findings": [],
        "checks_run": ["python -m unittest"],
    }


def evaluator(request: AgentRequest) -> dict[str, Any]:
    return {
        "recommendation": "ACCEPT",
        "requirements": [
            {"requirement": "multiply and divide", "status": "met", "evidence": "calc/ops.py"},
            {"requirement": "command-line interface", "status": "met", "evidence": "calc/cli.py"},
            {"requirement": "tests", "status": "met", "evidence": "tests/test_ops.py passes"},
        ],
        "unresolved_risks": [],
        "discrepancies": [],
        "explanation": "All requirements are met and verification passes.",
    }


HANDLERS: dict[Role, Callable[[AgentRequest], dict[str, Any]]] = {
    Role.DIRECTOR: director,
    Role.IMPLEMENTER: implementer,
    Role.REVIEWER: reviewer,
    Role.EVALUATOR: evaluator,
}


def _activity(request: AgentRequest) -> list[str]:
    key = request.task_key or ""
    if request.role is Role.DIRECTOR:
        return ["Read README.md", "Read calc/core.py", "Grep 'def '", "Read tests/test_core.py"]
    if request.role is Role.REVIEWER:
        return ["Read calc/ops.py", "Read tests/test_ops.py", "Bash python -m unittest"]
    if request.role is Role.EVALUATOR:
        return ["Read calc/cli.py", "Read the review", "Bash python -m calc.cli 6 x 7"]
    target = {"ops": "calc/ops.py", "cli": "calc/cli.py", "tests": "tests/test_ops.py"}
    path = target.get(key, "README.md" if key == "docs" else "calc/ops.py")
    return [f"Read {path}", "Read calc/core.py", f"Edit {path}", "Bash python -m unittest"]


class DemoAgent:
    """One simulated agent CLI; ``name`` is what the store and dashboard show."""

    def __init__(self, name: str, speed: float) -> None:
        self.name = name
        self.speed = speed

    async def execute(
        self,
        request: AgentRequest,
        *,
        timeout_seconds: int,
        on_process_start: ProcessStarted | None = None,
        on_progress: Progress | None = None,
    ) -> AgentResult:
        steps = _activity(request)
        pause = WORK[request.role] / self.speed / (len(steps) + 1)
        for step in steps:
            await asyncio.sleep(pause)
            if on_progress:
                on_progress(step)
        await asyncio.sleep(pause)
        output = await asyncio.to_thread(HANDLERS[request.role], request)
        return AgentResult(
            output=output,
            raw_text="(crew demo)",
            cost_usd=COST[request.role],
            duration_seconds=round(WORK[request.role] / self.speed, 1),
            metadata={"models": ["demo"]},
        )


def demo_provider(settings: FakeSettings) -> AgentProvider:
    if not settings.mixed:
        return DemoAgent("fake (demo)", settings.speed)
    agents = {label: DemoAgent(label, settings.speed) for label in set(MIXED_LABELS.values())}
    return RoleRouter(
        {role: agents[label] for role, label in MIXED_LABELS.items()}, {}, name="demo (mixed)"
    )


def write_demo_project(root: Path) -> None:
    """The small calculator project `crew demo` starts from."""
    files = {
        "README.md": "# calc\n\nA tiny calculator used by the CREW demo.\n",
        "calc/__init__.py": "",
        "calc/core.py": (
            "def add(a: float, b: float) -> float:\n    return a + b\n\n\n"
            "def subtract(a: float, b: float) -> float:\n    return a - b\n"
        ),
        "tests/__init__.py": "",
        "tests/test_core.py": (
            "import unittest\n\nfrom calc.core import add, subtract\n\n\n"
            "class CoreTest(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
            "    def test_subtract(self):\n        self.assertEqual(subtract(2, 3), -1)\n"
        ),
        ".gitignore": "__pycache__/\n",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
