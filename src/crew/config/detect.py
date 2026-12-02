"""Detect how a repository is built and tested, for ``crew init``.

Without verification commands CREW has no test evidence, and without shell rules
Implementers write code they cannot build or test. Both used to be empty after
``init``; this fills them from the build files at the repository root. Only the
root is inspected, nothing is executed, and the developer sees the result.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

# npm writes this placeholder into package.json when there are no tests.
_NPM_PLACEHOLDER_TEST = "no test specified"


@dataclass
class DetectedStack:
    name: str
    verification_commands: list[list[str]] = field(default_factory=list)
    # Commands (as typed in a shell) Implementers may run; turned into scoped rules.
    implementer_commands: list[str] = field(default_factory=list)
    reviewer_commands: list[str] = field(default_factory=list)

    def rules(self, commands: list[str]) -> list[str]:
        tool = "PowerShell" if os.name == "nt" else "Bash"
        return [f"{tool}({c}:*)" for c in commands]


def _wrapper(root: Path, name: str, fallback: str) -> str:
    # Wrapper scripts are POSIX shell scripts; on Windows use the installed tool.
    return f"./{name}" if os.name != "nt" and (root / name).is_file() else fallback


def _python(root: Path) -> DetectedStack | None:
    pyproject = root / "pyproject.toml"
    if not pyproject.is_file():
        return None
    text = pyproject.read_text(encoding="utf-8", errors="replace")
    has_tests = "pytest" in text or (root / "tests").is_dir()
    if (root / "uv.lock").is_file():
        stack = DetectedStack("Python (uv)")
        run = "uv run"
    else:
        stack = DetectedStack("Python")
        run = "python -m"
    if has_tests:
        stack.verification_commands.append([*run.split(), "pytest"])
        stack.implementer_commands.append(f"{run} pytest")
        stack.reviewer_commands.append(f"{run} pytest")
    if "ruff" in text:
        stack.implementer_commands.append(f"{run} ruff")
    return stack if stack.implementer_commands else None


def _node(root: Path) -> DetectedStack | None:
    manifest = root / "package.json"
    if not manifest.is_file():
        return None
    try:
        scripts = json.loads(manifest.read_text(encoding="utf-8")).get("scripts") or {}
    except (json.JSONDecodeError, AttributeError):
        return None
    if not isinstance(scripts, dict):
        return None
    if (root / "pnpm-lock.yaml").is_file():
        pm = "pnpm"
    elif (root / "yarn.lock").is_file():
        pm = "yarn"
    else:
        pm = "npm"
    stack = DetectedStack(f"Node.js ({pm})")
    test = str(scripts.get("test", ""))
    if test and _NPM_PLACEHOLDER_TEST not in test:
        stack.verification_commands.append([pm, "test"])
        stack.implementer_commands.append(f"{pm} test")
        stack.reviewer_commands.append(f"{pm} test")
    for script in ("build", "lint", "typecheck"):
        if script in scripts:
            stack.implementer_commands.append(f"{pm} run {script}")
    return stack if stack.implementer_commands else None


def _maven(root: Path) -> DetectedStack | None:
    if not (root / "pom.xml").is_file():
        return None
    mvn = _wrapper(root, "mvnw", "mvn")
    stack = DetectedStack("Maven")
    stack.verification_commands.append([mvn, "-q", "-B", "verify"])
    stack.implementer_commands += [f"{mvn} -q -B {goal}" for goal in ("verify", "test", "compile")]
    stack.reviewer_commands += [f"{mvn} -q -B test"]
    return stack


def _gradle(root: Path) -> DetectedStack | None:
    if not any((root / f).is_file() for f in ("build.gradle", "build.gradle.kts")):
        return None
    gradle = _wrapper(root, "gradlew", "gradle")
    stack = DetectedStack("Gradle")
    stack.verification_commands.append([gradle, "--quiet", "test"])
    stack.implementer_commands += [f"{gradle} --quiet {t}" for t in ("test", "build")]
    stack.reviewer_commands += [f"{gradle} --quiet test"]
    return stack


def _go(root: Path) -> DetectedStack | None:
    if not (root / "go.mod").is_file():
        return None
    stack = DetectedStack("Go")
    stack.verification_commands.append(["go", "test", "./..."])
    stack.implementer_commands += ["go test", "go build", "go vet"]
    stack.reviewer_commands += ["go test"]
    return stack


def _cargo(root: Path) -> DetectedStack | None:
    if not (root / "Cargo.toml").is_file():
        return None
    stack = DetectedStack("Rust (cargo)")
    stack.verification_commands.append(["cargo", "test"])
    stack.implementer_commands += ["cargo test", "cargo build", "cargo check"]
    stack.reviewer_commands += ["cargo test"]
    return stack


_DETECTORS = (_python, _node, _maven, _gradle, _go, _cargo)


def detect_stacks(root: Path) -> list[DetectedStack]:
    """All recognised build systems at ``root`` (a monorepo root can have several)."""
    return [stack for detect in _DETECTORS if (stack := detect(root))]
