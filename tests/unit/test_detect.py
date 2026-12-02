import json
import os
from pathlib import Path

import pytest

from crew.config.detect import detect_stacks
from crew.config.schema import ClaudeCodeSettings
from crew.security.execution_policy import parse_verification_command

SHELL = "PowerShell" if os.name == "nt" else "Bash"


def _write(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        (root / name).write_text(content)
    return root


def test_nothing_recognised_in_an_empty_repository(tmp_path: Path):
    assert detect_stacks(tmp_path) == []


def test_python_without_uv_uses_the_interpreter(tmp_path: Path):
    _write(tmp_path, {"pyproject.toml": "[tool.ruff]\n"})
    (tmp_path / "tests").mkdir()
    [stack] = detect_stacks(tmp_path)
    assert stack.verification_commands == [["python", "-m", "pytest"]]
    assert stack.implementer_commands == ["python -m pytest", "python -m ruff"]


def test_python_project_without_tests_or_tools_is_not_configured(tmp_path: Path):
    _write(tmp_path, {"pyproject.toml": '[project]\nname = "x"\n'})
    assert detect_stacks(tmp_path) == []


def test_node_uses_the_lockfile_package_manager_and_real_scripts(tmp_path: Path):
    scripts = {"test": "vitest run", "build": "tsc", "start": "node ."}
    _write(tmp_path, {"package.json": json.dumps({"scripts": scripts}), "pnpm-lock.yaml": ""})
    [stack] = detect_stacks(tmp_path)
    assert stack.verification_commands == [["pnpm", "test"]]
    assert stack.implementer_commands == ["pnpm test", "pnpm run build"]


def test_npm_placeholder_test_script_is_not_a_test_suite(tmp_path: Path):
    placeholder = 'echo "Error: no test specified" && exit 1'
    _write(tmp_path, {"package.json": json.dumps({"scripts": {"test": placeholder}})})
    assert detect_stacks(tmp_path) == []


def test_invalid_package_json_is_ignored(tmp_path: Path):
    _write(tmp_path, {"package.json": "{not json"})
    assert detect_stacks(tmp_path) == []


@pytest.mark.skipif(os.name == "nt", reason="wrapper scripts are used on POSIX only")
def test_maven_prefers_the_wrapper(tmp_path: Path):
    _write(tmp_path, {"pom.xml": "<project/>", "mvnw": "#!/bin/sh\n"})
    [stack] = detect_stacks(tmp_path)
    assert stack.verification_commands == [["./mvnw", "-q", "-B", "verify"]]


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        ({"pom.xml": "<project/>"}, ["mvn", "-q", "-B", "verify"]),
        ({"build.gradle.kts": ""}, ["gradle", "--quiet", "test"]),
        ({"go.mod": "module x\n"}, ["go", "test", "./..."]),
        ({"Cargo.toml": "[package]\n"}, ["cargo", "test"]),
    ],
)
def test_other_build_systems(tmp_path: Path, files: dict[str, str], expected: list[str]):
    [stack] = detect_stacks(_write(tmp_path, files))
    assert stack.verification_commands == [expected]


def test_several_build_systems_at_the_root_are_all_detected(tmp_path: Path):
    _write(tmp_path, {"go.mod": "module x\n", "Cargo.toml": "[package]\n"})
    assert [s.name for s in detect_stacks(tmp_path)] == ["Go", "Rust (cargo)"]


def test_detected_commands_pass_crew_validation(tmp_path: Path):
    """Rules must be accepted by the config schema and commands by the execution policy."""
    _write(
        tmp_path,
        {
            "pyproject.toml": "pytest ruff",
            "uv.lock": "",
            "package.json": json.dumps({"scripts": {"test": "jest", "lint": "eslint ."}}),
            "pom.xml": "<project/>",
            "go.mod": "module x\n",
            "Cargo.toml": "[package]\n",
        },
    )
    for stack in detect_stacks(tmp_path):
        rules = stack.rules(stack.implementer_commands + stack.reviewer_commands)
        assert all(r.startswith(f"{SHELL}(") for r in rules)
        ClaudeCodeSettings(implementer_bash_rules=rules)
        for command in stack.verification_commands:
            parse_verification_command(command, resolve=False)
