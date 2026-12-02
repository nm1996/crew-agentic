import os
from pathlib import Path

import pytest

from crew.application.project import init_project
from crew.config.loader import ProjectPaths, load_config
from crew.domain.errors import PreconditionError
from crew.persistence.database import schema_status
from tests.conftest import git


def test_init_creates_project_layout(repo: Path):
    result = init_project(repo, provider="fake")
    paths = ProjectPaths(repo)
    assert paths.config_file.is_file()
    assert (paths.context_dir / "project.md").is_file()
    assert load_config(paths).provider.default == "fake"
    current, head = schema_status(paths.db_file)
    assert current == head is not None
    assert ".crew/" in (repo / ".git" / "info" / "exclude").read_text()
    assert result.created


def test_init_keeps_crew_state_out_of_git_status(repo: Path):
    init_project(repo)
    assert git(repo, "status", "--porcelain").strip() == ""


def test_init_is_idempotent_and_never_overwrites(repo: Path):
    init_project(repo, name="first")
    paths = ProjectPaths(repo)
    notes = paths.context_dir / "project.md"
    notes.write_text("my notes")
    original = paths.config_file.read_text()

    result = init_project(repo, name="second")

    assert paths.config_file.read_text() == original
    assert notes.read_text() == "my notes"
    assert not result.created
    exclude = (repo / ".git" / "info" / "exclude").read_text()
    assert exclude.count(".crew/") == 1


def test_init_refuses_outside_git(tmp_path: Path):
    with pytest.raises(PreconditionError, match="not inside a Git repository"):
        init_project(tmp_path)


def test_init_from_subdirectory_uses_repo_root(repo: Path):
    sub = repo / "pkg"
    sub.mkdir()
    result = init_project(sub)
    assert result.root == repo


SHELL = "PowerShell" if os.name == "nt" else "Bash"


def test_init_writes_cheaper_defaults_for_new_projects(repo: Path):
    init_project(repo, provider="fake")
    config = load_config(ProjectPaths(repo))
    assert config.provider.claude_code.profile == "balanced"
    assert config.execution.review_context == "summary"
    assert config.execution.skip_evaluation_max_lines == 150


def test_init_detects_the_build_and_lets_agents_run_tests(repo: Path):
    (repo / "pyproject.toml").write_text('[project]\nname = "x"\n[tool.pytest.ini_options]\n')
    (repo / "uv.lock").write_text("")

    result = init_project(repo, provider="fake")

    assert result.detected == ["Python (uv)"]
    config = load_config(ProjectPaths(repo))
    assert config.execution.verification_commands == [["uv", "run", "pytest"]]
    assert config.provider.claude_code.implementer_bash_rules == [f"{SHELL}(uv run pytest:*)"]
    assert config.provider.claude_code.reviewer_bash_rules == [f"{SHELL}(uv run pytest:*)"]


def test_init_without_detection_leaves_commands_empty(repo: Path):
    (repo / "go.mod").write_text("module example.com/x\n")
    result = init_project(repo, provider="fake", detect=False)
    config = load_config(ProjectPaths(repo))
    assert result.detected == []
    assert config.execution.verification_commands == []
    assert config.provider.claude_code.implementer_bash_rules == []


def test_detection_never_changes_an_existing_config(repo: Path):
    init_project(repo, provider="fake")
    original = ProjectPaths(repo).config_file.read_text()
    (repo / "Cargo.toml").write_text('[package]\nname = "x"\n')
    result = init_project(repo, provider="fake")
    assert ProjectPaths(repo).config_file.read_text() == original
    assert result.detected == []
