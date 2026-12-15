"""Validated project configuration (``.crew/config.yaml``).

Hard safety limits live here, in code, so that editing YAML cannot weaken them:
approval gates cannot be disabled and implementer concurrency cannot exceed
``MAX_IMPLEMENTERS_HARD_LIMIT``.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CONFIG_VERSION: Literal[1] = 1
MAX_IMPLEMENTERS_HARD_LIMIT = 2
MAX_CORRECTION_CYCLES_HARD_LIMIT = 5
SHELL_RULE_PREFIXES = ("Bash(", "PowerShell(")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ProjectSettings(_Strict):
    name: str = Field(min_length=1)


Effort = Literal["low", "medium", "high", "xhigh", "max"]
RoleName = Literal["director", "implementer", "reviewer", "evaluator"]
CostProfile = Literal["default", "balanced", "economy"]


class RoleSettings(_Strict):
    """Per-role model and effort; ``None`` means "inherit"."""

    model: str | None = None  # alias such as "opus", "sonnet", "haiku", or a full model id
    effort: Effort | None = None  # passed as --effort


# Defaults each cost profile applies before explicit `roles` entries.
# Chosen from the measured reference run (docs/examples/spring-boot-crud.md):
# implementation dominates cost; review/evaluation read evidence and need less.
PROFILE_ROLES: dict[str, dict[str, RoleSettings]] = {
    "default": {},
    "balanced": {
        "director": RoleSettings(effort="medium"),
        "implementer": RoleSettings(effort="medium"),
        "reviewer": RoleSettings(model="sonnet", effort="medium"),
        "evaluator": RoleSettings(model="sonnet", effort="low"),
    },
    "economy": {
        "director": RoleSettings(model="sonnet", effort="medium"),
        "implementer": RoleSettings(model="sonnet", effort="medium"),
        "reviewer": RoleSettings(model="sonnet", effort="low"),
        "evaluator": RoleSettings(model="haiku", effort="low"),
    },
}


class ClaudeCodeSettings(_Strict):
    executable: str = "claude"
    timeout_seconds: int = Field(default=1800, ge=30, le=4 * 3600)
    model: str | None = None  # default model for every role
    # Cost profile: per-role model/effort defaults (see PROFILE_ROLES).
    profile: CostProfile = "default"
    # Explicit per-role overrides; win over the profile and over `model`.
    roles: dict[RoleName, RoleSettings] = Field(default_factory=dict)
    max_budget_usd: float | None = Field(default=None, gt=0)
    # Always passed as --restricted. Kept as a key only so older configs that set
    # it still load; it cannot be turned off.
    restricted: Literal[True] = True
    # Bash permission rules granted to Implementers in addition to file edits,
    # in Claude Code permission-rule syntax, e.g. "Bash(uv run pytest:*)".
    implementer_bash_rules: list[str] = Field(default_factory=list)
    reviewer_bash_rules: list[str] = Field(default_factory=list)

    @field_validator("implementer_bash_rules", "reviewer_bash_rules")
    @classmethod
    def _only_scoped_bash(cls, rules: list[str]) -> list[str]:
        return only_scoped_shell_rules(rules)


def only_scoped_shell_rules(rules: list[str]) -> list[str]:
    for rule in rules:
        scoped = rule.startswith(SHELL_RULE_PREFIXES) and rule.endswith(")")
        inner = rule[rule.find("(") + 1 : -1].strip()
        if not scoped or inner in {"", "*", ":*"}:
            raise ValueError(
                f"invalid shell rule {rule!r}: use a scoped rule such as "
                "'Bash(uv run pytest:*)' (or 'PowerShell(...)' on Windows)"
            )
    return rules


def role_settings(settings: ClaudeCodeSettings, role: str) -> RoleSettings:
    """Effective model/effort for ``role``: explicit roles > profile > global model."""
    explicit = settings.roles.get(role) or RoleSettings()  # type: ignore[call-overload]
    profile = PROFILE_ROLES[settings.profile].get(role, RoleSettings())
    return RoleSettings(
        model=explicit.model or profile.model or settings.model,
        effort=explicit.effort or profile.effort,
    )


class AgentCliSettings(_Strict):
    """Settings shared by the non-Claude agent CLIs (D32)."""

    executable: str
    timeout_seconds: int = Field(default=1800, ge=30, le=4 * 3600)
    model: str | None = None  # default model for every role that uses this provider
    roles: dict[RoleName, RoleSettings] = Field(default_factory=dict)

    def role_settings(self, role: str) -> RoleSettings:
        explicit = self.roles.get(role) or RoleSettings()  # type: ignore[call-overload]
        return RoleSettings(model=explicit.model or self.model, effort=explicit.effort)


class CodexSettings(AgentCliSettings):
    executable: str = "codex"


class GeminiSettings(AgentCliSettings):
    executable: str = "gemini"
    # Run Gemini's tools in its container/Seatbelt sandbox (`--sandbox`); needs Docker,
    # Podman or macOS Seatbelt as described in the Gemini CLI documentation.
    sandbox: bool = False
    # Shell rules for Gemini agents, same syntax as provider.claude_code's; only
    # `Bash(cmd:*)` prefixes translate to Gemini policy. null = use provider.claude_code's.
    implementer_bash_rules: list[str] | None = None
    reviewer_bash_rules: list[str] | None = None

    @field_validator("implementer_bash_rules", "reviewer_bash_rules")
    @classmethod
    def _only_scoped_bash(cls, rules: list[str] | None) -> list[str] | None:
        return None if rules is None else only_scoped_shell_rules(rules)

    def shell_rules(self, role: str, fallback: list[str]) -> list[str]:
        rules = self.implementer_bash_rules if role == "implementer" else self.reviewer_bash_rules
        return fallback if rules is None else rules


class AiderSettings(AgentCliSettings):
    executable: str = "aider"


class FakeSettings(_Strict):
    """The offline provider. ``demo`` runs the scripted `crew demo` agents (D33)."""

    scenario: Literal["default", "demo"] = "default"
    speed: float = Field(default=1.0, gt=0, le=100)  # demo only: higher is faster
    mixed: bool = False  # demo only: show roles as Claude/Codex/Gemini (simulated)


ProviderName = Literal["claude_code", "codex", "gemini", "aider", "fake"]
# Providers that report what an execution cost in USD; run budgets need it.
COST_REPORTING_PROVIDERS = frozenset({"claude_code", "aider", "fake"})
# Aider edits files from a message; it cannot answer with a structured plan or review.
IMPLEMENTER_ONLY_PROVIDERS = frozenset({"aider"})


class ProviderSettings(_Strict):
    default: ProviderName = "claude_code"
    # Per-role provider, e.g. {"implementer": "codex"}; other roles use `default`.
    roles: dict[RoleName, ProviderName] = Field(default_factory=dict)
    claude_code: ClaudeCodeSettings = Field(default_factory=ClaudeCodeSettings)
    codex: CodexSettings = Field(default_factory=CodexSettings)
    gemini: GeminiSettings = Field(default_factory=GeminiSettings)
    aider: AiderSettings = Field(default_factory=AiderSettings)
    fake: FakeSettings = Field(default_factory=FakeSettings)

    @model_validator(mode="after")
    def _roles_fit_providers(self) -> ProviderSettings:
        if self.default in IMPLEMENTER_ONLY_PROVIDERS:
            raise ValueError(
                f"provider.default cannot be {self.default!r}: it can only implement. "
                f"Set provider.roles.implementer: {self.default} instead."
            )
        for role, name in self.roles.items():
            if name in IMPLEMENTER_ONLY_PROVIDERS and role != "implementer":
                raise ValueError(f"provider.roles.{role} cannot be {name!r}: it can only implement")
        return self

    def for_role(self, role: str) -> ProviderName:
        return self.roles.get(role) or self.default  # type: ignore[call-overload]

    def in_use(self) -> set[str]:
        roles = ("director", "implementer", "reviewer", "evaluator")
        return {self.for_role(role) for role in roles}


class ExecutionSettings(_Strict):
    max_implementers: int = Field(default=2, ge=1, le=MAX_IMPLEMENTERS_HARD_LIMIT)
    max_correction_cycles: int = Field(default=2, ge=0, le=MAX_CORRECTION_CYCLES_HARD_LIMIT)
    max_task_attempts: int = Field(default=2, ge=1, le=3)
    # Total spend limit for one run (sum of provider-reported costs). None = no limit.
    max_run_budget_usd: float | None = Field(default=None, gt=0)
    command_timeout_seconds: int = Field(default=600, ge=5, le=3 * 3600)
    command_output_limit_bytes: int = Field(default=200_000, ge=1_000, le=5_000_000)
    preserve_worktrees_on_failure: bool = True
    # Commands CREW itself runs in the integration worktree as test evidence.
    # Parsed with shlex, executed without a shell.
    # Each entry is a string (split like a shell, never run by one) or an
    # explicit argv list such as ["python", "-m", "pytest"] (most portable).
    verification_commands: list[str | list[str]] = Field(default_factory=list)
    # What to do when merging task branches conflicts: "agent" asks an Implementer
    # to resolve the conflict markers (CREW verifies and commits); "fail" stops.
    conflict_resolution: Literal["agent", "fail"] = "agent"
    # Planned tasks whose expected files overlap get a dependency on each other, so
    # they never run in parallel on the same file (the usual cause of conflicts).
    serialize_shared_files: bool = True
    # How much of the integrated diff Reviewer and Evaluator get in their prompt:
    # "full" embeds the whole diff; "summary" embeds stats, the file list and the
    # first part of the patch, and they open files with their Read tool.
    review_context: Literal["full", "summary"] = "full"
    # Skip the External Evaluator when the integrated change has at most this many
    # added+removed lines, at least one verification command ran and all passed, and
    # no blocking review finding is left. None (default) = always evaluate.
    skip_evaluation_max_lines: int | None = Field(default=None, ge=1)
    # Isolation for verification commands; see crew/security/sandbox.py.
    sandbox: Literal["none", "bwrap", "docker"] = "none"
    sandbox_image: str | None = None  # required for docker
    sandbox_network: bool = False
    sandbox_writable_paths: list[str] = Field(default_factory=list)  # e.g. ["~/.cache/uv"]

    @model_validator(mode="after")
    def _docker_needs_image(self) -> ExecutionSettings:
        if self.sandbox == "docker" and not self.sandbox_image:
            raise ValueError("execution.sandbox_image is required when sandbox is 'docker'")
        return self


class GitSettings(_Strict):
    branch_prefix: str = "crew"
    worktree_directory: str = ".crew/worktrees"

    @field_validator("branch_prefix")
    @classmethod
    def _safe_prefix(cls, value: str) -> str:
        if not value or value.startswith(("-", "/")) or ".." in value or " " in value:
            raise ValueError("branch_prefix must be a simple ref component such as 'crew'")
        return value.rstrip("/")

    @field_validator("worktree_directory")
    @classmethod
    def _inside_crew(cls, value: str) -> str:
        if not value.startswith(".crew/") or ".." in value:
            raise ValueError("worktree_directory must live under .crew/ (CREW-owned paths only)")
        return value.rstrip("/")


class ApprovalSettings(_Strict):
    # Literal[True]: the MVP does not allow disabling mandatory approval gates.
    require_plan_approval: Literal[True] = True
    require_final_approval: Literal[True] = True
    # When an agent asks for something outside its rules: "off" denies silently
    # (default); "ask" asks the developer in the terminal. Destructive and network
    # commands are denied either way.
    permission_prompts: Literal["off", "ask"] = "off"
    permission_timeout_seconds: int = Field(default=300, ge=10, le=3600)


class ContextSettings(_Strict):
    max_files_listed: int = Field(default=400, ge=10, le=5000)
    # Glob patterns never included in collected context (in addition to built-ins).
    exclude: list[str] = Field(default_factory=list)


_ENV_NAME = r"^[A-Z_][A-Z0-9_]*$"


class JiraSettings(_Strict):
    kind: Literal["jira"] = "jira"
    base_url: str = Field(pattern=r"^https://", description="e.g. https://acme.atlassian.net")
    email_env: str = Field(default="JIRA_EMAIL", pattern=_ENV_NAME)
    token_env: str = Field(default="JIRA_API_TOKEN", pattern=_ENV_NAME)
    # On `crew publish`: comment with the PR link/summary, and optionally transition.
    comment_on_publish: bool = True
    transition_on_publish: str | None = None  # e.g. "In Review"


class GitHubSettings(_Strict):
    kind: Literal["github"] = "github"
    repo: str = Field(pattern=r"^[\w.-]+/[\w.-]+$", description="owner/name")
    remote: str = "origin"
    base_branch: str | None = None  # default: the run's base branch
    token_env: str = Field(default="GITHUB_TOKEN", pattern=_ENV_NAME)
    api_url: str = Field(default="https://api.github.com", pattern=r"^https://")


class GitLabSettings(_Strict):
    kind: Literal["gitlab"] = "gitlab"
    project: str = Field(pattern=r"^[\w.-]+(/[\w.-]+)+$", description="group/[subgroup/]name")
    remote: str = "origin"
    base_branch: str | None = None  # default: the run's base branch
    token_env: str = Field(default="GITLAB_TOKEN", pattern=_ENV_NAME)
    api_url: str = Field(default="https://gitlab.com/api/v4", pattern=r"^https://")


class ConfluenceSettings(_Strict):
    kind: Literal["confluence"] = "confluence"
    base_url: str = Field(pattern=r"^https://", description="e.g. https://acme.atlassian.net")
    email_env: str = Field(default="CONFLUENCE_EMAIL", pattern=_ENV_NAME)
    token_env: str = Field(default="CONFLUENCE_API_TOKEN", pattern=_ENV_NAME)
    space_id: str | None = None  # where `crew publish --docs` creates pages
    parent_id: str | None = None


class FolderDocsSettings(_Strict):
    """Documentation as Markdown files in a folder (no credentials needed)."""

    kind: Literal["folder"] = "folder"
    path: str = "docs/crew-reports"


class IntegrationSettings(_Strict):
    issue_tracker: JiraSettings | None = None
    code_host: GitHubSettings | GitLabSettings | None = Field(default=None, discriminator="kind")
    docs: ConfluenceSettings | FolderDocsSettings | None = Field(default=None, discriminator="kind")


class CrewConfig(_Strict):
    version: Literal[1] = CONFIG_VERSION
    project: ProjectSettings
    provider: ProviderSettings = Field(default_factory=ProviderSettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)
    git: GitSettings = Field(default_factory=GitSettings)
    approvals: ApprovalSettings = Field(default_factory=ApprovalSettings)
    context: ContextSettings = Field(default_factory=ContextSettings)
    integrations: IntegrationSettings = Field(default_factory=IntegrationSettings)

    @model_validator(mode="after")
    def _budget_needs_costs(self) -> CrewConfig:
        if self.execution.max_run_budget_usd is None:
            return self
        blind = sorted(self.provider.in_use() - COST_REPORTING_PROVIDERS)
        if blind:
            raise ValueError(
                f"execution.max_run_budget_usd cannot be enforced: {', '.join(blind)} "
                "do(es) not report cost. Remove the budget or use providers that report it."
            )
        return self
