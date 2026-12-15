"""Per-role providers through a whole run (D32), with fake providers standing in."""

from __future__ import annotations

import pytest

from crew.agents.runtime import shell_rules_for
from crew.application.doctor import Level, run_doctor
from crew.application.project import configure, init_project, make_provider, open_project
from crew.config.schema import CrewConfig
from crew.dashboard import snapshot
from crew.domain.enums import Role, RunState
from crew.domain.errors import ConfigError
from crew.providers.codex import CodexProvider
from crew.providers.fake import FakeProvider
from crew.providers.gemini import GeminiProvider
from crew.providers.router import RoleRouter


def _config(**provider) -> CrewConfig:
    return CrewConfig.model_validate({"project": {"name": "t"}, "provider": provider})


def test_single_provider_is_used_directly():
    assert isinstance(make_provider(_config(default="fake")), FakeProvider)


def test_mixed_roles_build_a_router_with_each_providers_timeout():
    config = _config(
        roles={"implementer": "codex", "reviewer": "gemini"},
        codex={"timeout_seconds": 900},
    )
    router = make_provider(config)
    assert isinstance(router, RoleRouter)
    assert isinstance(router.providers[Role.IMPLEMENTER], CodexProvider)
    assert isinstance(router.providers[Role.REVIEWER], GeminiProvider)
    assert router.timeouts[Role.IMPLEMENTER] == 900
    assert router.name_for(Role.DIRECTOR) == "claude_code"


def test_each_execution_records_the_provider_that_ran_it(make_orch, project):
    planner, builder = FakeProvider(name="claude_code"), FakeProvider(name="codex")
    router = RoleRouter(
        {
            Role.DIRECTOR: planner,
            Role.IMPLEMENTER: builder,
            Role.REVIEWER: planner,
            Role.EVALUATOR: planner,
        },
        {},
    )
    orch = make_orch(provider=router)
    run = orch.approve_plan(orch.start_run("Add a feature").id)
    assert run.state == RunState.AWAITING_FINAL_APPROVAL
    by_role = {(e.role, e.provider) for e in project.store.executions(run.id)}
    assert ("director", "claude_code") in by_role
    assert ("implementer", "codex") in by_role
    assert not {p for r, p in by_role if r == "implementer"} - {"codex"}
    roles = snapshot.run_detail(project.store, run.id)["roles"]
    assert roles["implementer"]["providers"] == ["codex"]
    assert roles["director"]["providers"] == ["claude_code"]


def test_configure_picks_and_clears_a_provider_per_role(repo):
    init_project(repo, provider="fake")
    project = open_project(repo)
    config = configure(
        project, ["provider.roles.implementer=aider", "provider.roles.reviewer=gemini"]
    )
    assert config.provider.roles == {"implementer": "aider", "reviewer": "gemini"}
    config = configure(open_project(repo), ["provider.roles.reviewer=null"])
    assert config.provider.roles == {"implementer": "aider"}
    assert open_project(repo).config.provider.for_role("implementer") == "aider"


def test_configure_still_rejects_bad_choices(repo):
    init_project(repo, provider="fake")
    with pytest.raises(ConfigError):
        configure(open_project(repo), ["provider.roles.reviewer=aider"])  # implementer only
    with pytest.raises(ConfigError):
        configure(open_project(repo), ["provider.roles.implementer=chatgpt"])
    with pytest.raises(ConfigError):
        configure(open_project(repo), ["provider.nonsense=1"])


def test_doctor_checks_the_providers_in_use(repo):
    init_project(repo, provider="fake")
    configure(
        open_project(repo),
        ["provider.roles.implementer=codex", "provider.codex.executable=no-such-codex"],
    )
    checks = {c.name: c for c in run_doctor(repo)}
    assert checks["Codex CLI"].level is Level.FAIL
    assert "Gemini CLI" not in checks


def test_shell_rules_come_from_the_provider_that_runs_the_role():
    config = _config(
        roles={"reviewer": "gemini", "implementer": "codex"},
        claude_code={
            "implementer_bash_rules": ["Bash(uv run pytest:*)"],
            "reviewer_bash_rules": ["Bash(uv run pytest:*)"],
        },
        gemini={"reviewer_bash_rules": ["Bash(npm test:*)"]},
    )
    assert shell_rules_for(Role.REVIEWER, config) == ("Bash(npm test:*)",)
    # Codex has no per-command rules; the Claude Code rules pass through unused.
    assert shell_rules_for(Role.IMPLEMENTER, config) == ("Bash(uv run pytest:*)",)
    assert shell_rules_for(Role.EVALUATOR, config) == ()
    # null (the default) falls back to the Claude Code rules.
    fallback = _config(
        roles={"reviewer": "gemini"}, claude_code={"reviewer_bash_rules": ["Bash(make:*)"]}
    )
    assert shell_rules_for(Role.REVIEWER, fallback) == ("Bash(make:*)",)


def test_gemini_shell_rules_are_validated_like_claude_codes():
    with pytest.raises(ValueError, match="invalid shell rule"):
        _config(gemini={"implementer_bash_rules": ["Bash(*)"]})
