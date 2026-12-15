"""Use cases that do not drive a run: opening a project, ``init``, ``configure``."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from crew.config.detect import detect_stacks
from crew.config.loader import (
    ProjectPaths,
    find_project_root,
    load_config,
    parse_config,
    write_config,
)
from crew.config.schema import (
    ClaudeCodeSettings,
    CrewConfig,
    ExecutionSettings,
    ProjectSettings,
    ProviderSettings,
)
from crew.domain.enums import Role
from crew.domain.errors import ConfigError, PreconditionError
from crew.orchestrator.engine import CURRENT_RUN, AskPermission, Notify, Orchestrator, Project
from crew.persistence.database import migrate
from crew.persistence.store import Store
from crew.providers.aider import AiderProvider
from crew.providers.base import AgentProvider
from crew.providers.claude_code.adapter import ClaudeCodeProvider
from crew.providers.codex import CodexProvider
from crew.providers.demo import demo_provider
from crew.providers.fake import FakeProvider
from crew.providers.gemini import GeminiProvider
from crew.providers.router import RoleRouter
from crew.security.execution_policy import classify_command
from crew.security.redaction import RedactingFilter
from crew.workspace.git import Git, GitRecorder
from crew.workspace.worktrees import WorkspaceManager

PROJECT_NOTES_TEMPLATE = """\
# Project notes for CREW agents

Everything in `.crew/context/*.md` is given to the Director as developer-written
context. Keep it short and factual. Never put secrets here.

## Conventions
- (e.g. "Use pytest; tests live in tests/; run `uv run pytest`")

## Architecture notes
- (e.g. "HTTP handlers live in app/api/, business logic in app/services/")

## Off-limits
- (e.g. "Do not touch migrations/ without asking")
"""

EXCLUDE_ENTRY = ".crew/"


def open_project(start: Path | None = None) -> Project:
    root = find_project_root(start)
    paths = ProjectPaths(root)
    config = load_config(paths)
    migrate(paths.db_file)  # cheap no-op when already at head
    return build_project(paths, config)


def build_project(paths: ProjectPaths, config: CrewConfig) -> Project:
    worktree_root = paths.root / config.git.worktree_directory
    store = Store.open(paths.db_file)
    git = Git(paths.root, owned_roots=(worktree_root,), recorder=_git_recorder(store))
    workspace = WorkspaceManager(
        git, paths.root, config.git.worktree_directory, config.git.branch_prefix
    )
    project = Project(paths=paths, config=config, store=store, git=git, workspace=workspace)
    _configure_file_logging(paths)
    return project


def _git_recorder(store: Store) -> GitRecorder:
    """Record git invocations made on behalf of a run in ``command_executions``."""

    def record(argv: list[str], cwd: Path, exit_code: int, stderr: str) -> None:
        run_id = CURRENT_RUN.get()
        if run_id is None:
            return  # inspection outside a run (doctor, status, init)
        store.record_command(
            run_id=run_id,
            purpose="git",
            category=classify_command(argv),
            argv_json=json.dumps(argv),
            cwd=str(cwd),
            exit_code=exit_code,
            stderr=stderr or None,
        )

    return record


def _single_provider(config: CrewConfig, name: str) -> tuple[AgentProvider, int]:
    settings = config.provider
    if name == "fake":
        if settings.fake.scenario == "demo":
            return demo_provider(settings.fake), settings.claude_code.timeout_seconds
        return FakeProvider(), settings.claude_code.timeout_seconds
    if name == "codex":
        return CodexProvider(settings.codex), settings.codex.timeout_seconds
    if name == "gemini":
        return GeminiProvider(settings.gemini), settings.gemini.timeout_seconds
    if name == "aider":
        return AiderProvider(settings.aider), settings.aider.timeout_seconds
    return ClaudeCodeProvider(settings.claude_code), settings.claude_code.timeout_seconds


def make_provider(config: CrewConfig) -> AgentProvider:
    names = {role: config.provider.for_role(role.value) for role in Role}
    if len(set(names.values())) == 1 and names[Role.DIRECTOR] in ("fake", "claude_code"):
        return _single_provider(config, names[Role.DIRECTOR])[0]
    built = {name: _single_provider(config, name) for name in set(names.values())}
    return RoleRouter(
        {role: built[name][0] for role, name in names.items()},
        {role: built[name][1] for role, name in names.items()},
    )


def make_orchestrator(
    project: Project,
    notify: Notify | None = None,
    provider: AgentProvider | None = None,
    ask_permission: AskPermission | None = None,
) -> Orchestrator:
    return Orchestrator(
        project, provider or make_provider(project.config), notify, ask_permission=ask_permission
    )


def _configure_file_logging(paths: ProjectPaths) -> None:
    logger = logging.getLogger("crew")
    if any(getattr(h, "_crew_file", False) for h in logger.handlers):
        return
    paths.logs_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.FileHandler(paths.logs_dir / "crew.log", encoding="utf-8")
    handler._crew_file = True  # type: ignore[attr-defined]
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    handler.addFilter(RedactingFilter())
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)


# ---- init -------------------------------------------------------------------


@dataclass
class InitResult:
    root: Path
    created: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)
    detected: list[str] = field(default_factory=list)  # build systems found by init


# Starting point for new projects (D27). The schema defaults stay unchanged, so
# configs written before 0.8.0 behave as they did.
NEW_PROJECT_PROFILE = "balanced"
NEW_PROJECT_REVIEW_CONTEXT = "summary"
NEW_PROJECT_SKIP_EVALUATION_MAX_LINES = 150


def new_project_config(
    root: Path, name: str, provider: str, *, detect: bool = True
) -> tuple[CrewConfig, list[str]]:
    """The config ``init`` writes, and the names of the build systems it detected."""
    stacks = detect_stacks(root) if detect else []
    verification: list[str | list[str]] = []
    implementer: list[str] = []
    reviewer: list[str] = []
    for stack in stacks:
        verification += stack.verification_commands
        implementer += stack.rules(stack.implementer_commands)
        reviewer += stack.rules(stack.reviewer_commands)
    config = CrewConfig(
        project=ProjectSettings(name=name),
        provider=ProviderSettings(
            default=provider,
            claude_code=ClaudeCodeSettings(
                profile=NEW_PROJECT_PROFILE,
                implementer_bash_rules=implementer,
                reviewer_bash_rules=reviewer,
            ),
        ),
        execution=ExecutionSettings(
            verification_commands=verification,
            review_context=NEW_PROJECT_REVIEW_CONTEXT,
            # Needs passing verification commands, so it only applies when some exist.
            skip_evaluation_max_lines=NEW_PROJECT_SKIP_EVALUATION_MAX_LINES,
        ),
    )
    return config, [s.name for s in stacks]


def init_project(
    directory: Path,
    *,
    name: str | None = None,
    provider: str = "claude_code",
    detect: bool = True,
) -> InitResult:
    """Create ``.crew/`` in the Git repository containing ``directory``.

    Idempotent and non-destructive: existing files are kept untouched.
    """
    git = Git(directory)
    if not git.is_repository():
        raise PreconditionError(
            f"{directory} is not inside a Git repository.",
            hint="CREW works on Git repositories: run `git init` (and commit) first.",
        )
    root = git.toplevel()
    paths = ProjectPaths(root)
    result = InitResult(root=root)

    for directory_path in (paths.crew_dir, paths.runs_dir, paths.context_dir, paths.logs_dir):
        directory_path.mkdir(parents=True, exist_ok=True)

    if paths.config_file.exists():
        load_config(paths)  # validate, but never overwrite
        result.kept.append(str(paths.config_file.relative_to(root)))
    else:
        config, result.detected = new_project_config(
            root, name or root.name, provider, detect=detect
        )
        write_config(paths, config)
        result.created.append(str(paths.config_file.relative_to(root)))

    notes = paths.context_dir / "project.md"
    if notes.exists():
        result.kept.append(str(notes.relative_to(root)))
    else:
        notes.write_text(PROJECT_NOTES_TEMPLATE, encoding="utf-8")
        result.created.append(str(notes.relative_to(root)))

    existed = paths.db_file.exists()
    migrate(paths.db_file)
    (result.kept if existed else result.created).append(str(paths.db_file.relative_to(root)))

    # Keep CREW state out of `git status` without editing a tracked .gitignore:
    # .git/info/exclude is local to this clone.
    exclude = git.git_path("info/exclude")  # shared by all worktrees of the clone
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if EXCLUDE_ENTRY not in current.splitlines():
        with exclude.open("a", encoding="utf-8") as fh:
            fh.write(("" if current.endswith("\n") or not current else "\n") + EXCLUDE_ENTRY + "\n")
        result.created.append(".git/info/exclude entry for .crew/")
    return result


# ---- configure --------------------------------------------------------------


def _coerce(value: str) -> Any:
    """Interpret a CLI value as YAML scalar/list (``2``, ``true``, ``[a, b]``)."""
    try:
        return yaml.safe_load(value)
    except yaml.YAMLError:
        return value


# Sections that are maps keyed by role: `provider.roles.implementer=codex` adds a key.
MAP_SECTIONS = frozenset({"roles"})


def configure(project: Project, assignments: list[str]) -> CrewConfig:
    """Apply ``dotted.key=value`` assignments, validate, then write atomically."""
    data = project.config.model_dump(mode="json")
    for assignment in assignments:
        if "=" not in assignment:
            raise ConfigError(f"expected key=value, got {assignment!r}")
        key, raw = assignment.split("=", 1)
        parts = key.strip().split(".")
        node = data
        for part in parts[:-1]:
            if not isinstance(node.get(part), dict):
                raise ConfigError(f"unknown configuration section {key!r}")
            node = node[part]
        value = _coerce(raw)
        if len(parts) > 1 and parts[-2] in MAP_SECTIONS:
            # Maps such as provider.roles take new keys; null removes one.
            if value is None:
                node.pop(parts[-1], None)
                continue
        elif parts[-1] not in node:
            raise ConfigError(f"unknown configuration key {key!r}")
        node[parts[-1]] = value
    config = parse_config(data, source="configure")
    write_config(project.paths, config)
    project.config = config
    return config


def config_as_json(config: CrewConfig) -> str:
    return json.dumps(config.model_dump(mode="json"), indent=2)
