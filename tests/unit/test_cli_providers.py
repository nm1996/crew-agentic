"""Codex, Gemini and Aider adapters and per-role provider routing (D32).

Process tests use Python stand-ins for the CLIs, so no real CLI or credentials are needed.
"""

import json
import re
import sys
import tomllib
from pathlib import Path

import pytest

from crew.agents.contracts import CONTRACTS, output_schema
from crew.config.schema import AiderSettings, CodexSettings, CrewConfig, GeminiSettings
from crew.domain.enums import Role
from crew.domain.errors import ProviderError
from crew.providers import aider, codex, gemini
from crew.providers.base import AgentRequest, AgentResult, Capabilities
from crew.providers.process import drop_nulls
from crew.providers.router import RoleRouter, provider_name
from crew.security.secret_files import SECRET_GLOBS

IMPLEMENTER_CAPS = Capabilities(
    can_edit_files=True,
    bash_rules=("Bash(uv run pytest:*)", "Bash(make)", "PowerShell(npm test:*)"),
    deny_read_globs=SECRET_GLOBS,
)
READ_ONLY_CAPS = Capabilities(can_edit_files=False, deny_read_globs=SECRET_GLOBS)


def make_request(role: Role, cwd: Path) -> AgentRequest:
    return AgentRequest(
        role=role,
        instructions="ROLE INSTRUCTIONS",
        prompt="do the thing",
        cwd=cwd,
        capabilities=IMPLEMENTER_CAPS if role is Role.IMPLEMENTER else READ_ONLY_CAPS,
        output_schema=output_schema(role),
        run_id="r1",
        execution_id="e1",
    )


def _value(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


def _stub(provider, tmp_path: Path, body: str, monkeypatch):
    script = tmp_path / "cli_stub.py"
    script.write_text(body)
    monkeypatch.setattr(provider, "resolve_command", lambda: [sys.executable, str(script)])
    return provider


# ---- Codex ------------------------------------------------------------------


@pytest.mark.parametrize("role", list(Role))
def test_codex_sandbox_follows_the_role(role, tmp_path):
    argv = codex.build_argv(
        CodexSettings(),
        make_request(role, tmp_path),
        ["codex"],
        schema_file=tmp_path / "s.json",
        last_message_file=tmp_path / "o.json",
    )
    expected = "workspace-write" if role is Role.IMPLEMENTER else "read-only"
    assert _value(argv, "--sandbox") == expected
    assert 'approval_policy="never"' in argv
    assert "sandbox_workspace_write.network_access=false" in argv
    assert {"--ignore-user-config", "--ignore-rules", "--ephemeral"} <= set(argv)
    assert _value(argv, "--cd") == str(tmp_path)
    assert argv[-1] == "-"  # prompt on stdin
    assert not any("dangerously" in a or "full-access" in a for a in argv)


def test_codex_model_and_effort_per_role(tmp_path):
    settings = CodexSettings(model="gpt-5.5", roles={"implementer": {"effort": "max"}})
    argv = codex.build_argv(
        settings,
        make_request(Role.IMPLEMENTER, tmp_path),
        ["codex"],
        schema_file=tmp_path / "s.json",
        last_message_file=tmp_path / "o.json",
    )
    assert _value(argv, "-m") == "gpt-5.5"
    assert 'model_reasoning_effort="xhigh"' in argv


@pytest.mark.parametrize("role", list(Role))
def test_strict_schema_requires_every_property_and_keeps_names(role):
    def objects(node):
        if isinstance(node, dict):
            if isinstance(node.get("properties"), dict):
                yield node
            for value in node.values():
                yield from objects(value)
        elif isinstance(node, list):
            for value in node:
                yield from objects(value)

    original = list(objects(output_schema(role)))
    strict = list(objects(codex.strict_schema(output_schema(role))))
    assert [sorted(o["properties"]) for o in original] == [
        sorted(o["properties"]) for o in strict
    ]
    for node in strict:
        assert node["additionalProperties"] is False
        assert set(node["required"]) == set(node["properties"])


def test_strict_answers_with_nulls_validate_after_drop_nulls():
    answer = {
        "assessment": "fine overall",
        "findings": [
            {
                "severity": "LOW",
                "category": "tests",
                "title": "Missing test",
                "file": None,
                "line_start": None,
                "line_end": None,
                "explanation": "No test for the error path",
                "evidence": None,
                "recommendation": None,
                "blocking": False,
            }
        ],
        "checks_run": None,
    }
    report = CONTRACTS[Role.REVIEWER].model_validate(drop_nulls(answer))
    assert report.findings[0].evidence == "" and report.checks_run == []


CODEX_STUB = """
import json, sys
args = sys.argv[1:]
prompt = sys.stdin.read()
schema = json.load(open(args[args.index('--output-schema') + 1]))
out = args[args.index('-o') + 1]
print(json.dumps({'type': 'thread.started', 'thread_id': 'th-1'}))
print(json.dumps({'type': 'item.started', 'item': {'id': '1', 'type': 'command_execution',
    'command': 'uv run pytest', 'aggregated_output': '', 'status': 'in_progress'}}))
print(json.dumps({'type': 'turn.completed', 'usage': {'input_tokens': 10, 'output_tokens': 5}}))
answer = {'understanding': prompt[:40], 'approach': 'strict=' + str(schema['additionalProperties']),
          'tasks': [], 'blocking_ambiguity': None}
open(out, 'w').write(json.dumps(answer))
"""


async def test_codex_execute_reads_the_answer_file(tmp_path, monkeypatch):
    provider = _stub(codex.CodexProvider(CodexSettings()), tmp_path, CODEX_STUB, monkeypatch)
    progress: list[str] = []
    result = await provider.execute(
        make_request(Role.DIRECTOR, tmp_path), timeout_seconds=30, on_progress=progress.append
    )
    assert result.output["understanding"].startswith("ROLE INSTRUCTIONS")
    assert result.output["approach"] == "strict=False"
    assert "blocking_ambiguity" not in result.output  # null dropped
    assert result.session_id == "th-1"
    assert result.metadata["usage"] == {"input_tokens": 10, "output_tokens": 5}
    assert result.cost_usd is None
    assert progress == ["Shell uv run pytest"]


async def test_codex_failure_without_answer_is_a_provider_error(tmp_path, monkeypatch):
    body = (
        "import json, sys\n"
        "print(json.dumps({'type': 'turn.failed', 'error': {'message': 'usage limit reached'}}))\n"
        "sys.exit(1)\n"
    )
    provider = _stub(codex.CodexProvider(CodexSettings()), tmp_path, body, monkeypatch)
    with pytest.raises(ProviderError) as info:
        await provider.execute(make_request(Role.DIRECTOR, tmp_path), timeout_seconds=30)
    assert info.value.kind == "rate_limited"


# ---- Gemini -----------------------------------------------------------------


def test_gemini_policy_denies_by_default_and_allows_only_the_role(tmp_path):
    implementer = tomllib.loads(gemini.policy_toml(IMPLEMENTER_CAPS))["rule"]
    reader = tomllib.loads(gemini.policy_toml(READ_ONLY_CAPS))["rule"]
    assert {"toolName": ["*"], "decision": "deny", "priority": 1} in implementer

    def allowed(rules):
        return {t for r in rules if r["decision"] == "allow" for t in r["toolName"]}

    assert {"write_file", "replace"} <= allowed(implementer)
    assert not {"write_file", "replace", "run_shell_command"} & allowed(reader)
    shell = [r for r in implementer if r["toolName"] == ["run_shell_command"]]
    # Only prefix rules translate; exact and PowerShell rules grant nothing.
    assert [r["commandPrefix"] for r in shell] == ["uv run pytest"]
    assert all(r["priority"] > 1 for r in implementer if r["decision"] == "allow")


@pytest.mark.parametrize(
    ("path", "denied"),
    [("/w/.env", True), ("/w/conf/server.pem", True), ("/w/app.py", False), ("/w/.envrc", False)],
)
def test_gemini_policy_denies_reading_secret_files(path, denied):
    rules = tomllib.loads(gemini.policy_toml(READ_ONLY_CAPS))["rule"]
    deny = next(r for r in rules if r.get("argsPattern"))
    assert deny["priority"] > max(r["priority"] for r in rules if r["decision"] == "allow")
    args = '\x00"file_path":' + json.dumps(path)
    assert bool(re.search(deny["argsPattern"], args)) is denied


def test_gemini_argv_never_skips_trust_or_auto_approves(tmp_path):
    argv = gemini.build_argv(
        GeminiSettings(model="pro"),
        make_request(Role.IMPLEMENTER, tmp_path),
        ["gemini"],
        tmp_path / "p.toml",
    )
    assert _value(argv, "--approval-mode") == "default"
    assert _value(argv, "--admin-policy") == str(tmp_path / "p.toml")
    assert _value(argv, "--output-format") == "stream-json"
    assert _value(argv, "-m") == "pro"
    assert "--skip-trust" not in argv and "--yolo" not in argv and "yolo" not in argv


GEMINI_STUB = """
import json, sys
args = sys.argv[1:]
policy = open(args[args.index('--admin-policy') + 1]).read()
prompt = sys.stdin.read()
emit = lambda **e: print(json.dumps(e))
emit(type='init', session_id='s-1', model='gemini-x')
emit(type='tool_use', tool_name='read_file', tool_id='1', parameters={'file_path': 'a.py'})
answer = json.dumps({'understanding': 'schema in prompt: ' + str('JSON Schema' in prompt),
                     'approach': 'policy has deny: ' + str('deny' in policy), 'tasks': []})
for i in range(0, len(answer), 20):
    emit(type='message', role='assistant', content=answer[i:i + 20], delta=True)
emit(type='result', status='success', stats={'input_tokens': 7, 'output_tokens': 3,
     'models': {'gemini-x': {}}})
"""


async def test_gemini_execute_joins_streamed_answer(tmp_path, monkeypatch):
    provider = _stub(gemini.GeminiProvider(GeminiSettings()), tmp_path, GEMINI_STUB, monkeypatch)
    progress: list[str] = []
    result = await provider.execute(
        make_request(Role.DIRECTOR, tmp_path), timeout_seconds=30, on_progress=progress.append
    )
    assert result.output["understanding"] == "schema in prompt: True"
    assert result.output["approach"] == "policy has deny: True"
    assert result.session_id == "s-1"
    assert result.metadata["usage"] == {"input_tokens": 7, "output_tokens": 3}
    assert result.metadata["models"] == ["gemini-x"]
    assert progress == ["read_file a.py"]


# ---- Aider ------------------------------------------------------------------


def test_aider_argv_turns_off_commits_shell_and_urls(tmp_path):
    argv = aider.build_argv(
        AiderSettings(model="sonnet"),
        make_request(Role.IMPLEMENTER, tmp_path),
        ["aider"],
        tmp_path,
    )
    for flag in (
        "--no-auto-commits",
        "--no-dirty-commits",
        "--no-suggest-shell-commands",
        "--no-detect-urls",
        "--no-auto-lint",
        "--no-auto-test",
        "--no-gitignore",
    ):
        assert flag in argv
    assert _value(argv, "--model") == "sonnet"
    assert _value(argv, "--message-file") == str(tmp_path / "task.md")


def test_aider_report_is_built_from_its_output():
    lines = [
        "Aider v0.90.0",
        "Applied edit to app/health.py",
        "Applied edit to tests/test_health.py",
        "Added a /health endpoint and a test for it.",
        "Tokens: 2.1k sent, 300 received. Cost: $0.0123 message, $0.0456 session.",
    ]
    report = aider.report_from_output(lines)
    assert report["changed_files"] == ["app/health.py", "tests/test_health.py"]
    assert "Added a /health endpoint" in report["summary"]
    assert CONTRACTS[Role.IMPLEMENTER].model_validate(report)
    assert aider.session_cost(lines) == pytest.approx(0.0456)


AIDER_STUB = """
import pathlib, sys
args = sys.argv[1:]
task = open(args[args.index('--message-file') + 1]).read()
pathlib.Path('feature.py').write_text('x = 1\\n')
pathlib.Path('.aider.tags.cache.v4').mkdir()
print('Applied edit to feature.py')
print('Done: ' + ('ROLE INSTRUCTIONS' in task and 'implemented' or 'no task'))
print('Tokens: 1k sent, 1k received. Cost: $0.01 message, $0.02 session.')
"""


async def test_aider_execute_edits_and_leaves_no_aider_files(tmp_path, monkeypatch):
    provider = _stub(aider.AiderProvider(AiderSettings()), tmp_path, AIDER_STUB, monkeypatch)
    worktree = tmp_path / "wt"
    worktree.mkdir()
    progress: list[str] = []
    result = await provider.execute(
        make_request(Role.IMPLEMENTER, worktree), timeout_seconds=30, on_progress=progress.append
    )
    assert (worktree / "feature.py").exists()
    assert not list(worktree.glob(".aider*"))
    assert result.output["changed_files"] == ["feature.py"]
    assert "implemented" in result.output["summary"]
    assert result.cost_usd == pytest.approx(0.02)
    assert progress == ["Edit feature.py"]


async def test_aider_refuses_other_roles(tmp_path):
    with pytest.raises(ProviderError):
        await aider.AiderProvider(AiderSettings()).execute(
            make_request(Role.REVIEWER, tmp_path), timeout_seconds=5
        )


# ---- configuration and routing ---------------------------------------------


def _config(**provider) -> CrewConfig:
    return CrewConfig.model_validate({"project": {"name": "t"}, "provider": provider})


def test_roles_choose_providers():
    config = _config(roles={"implementer": "codex", "reviewer": "gemini"})
    assert config.provider.for_role("implementer") == "codex"
    assert config.provider.for_role("director") == "claude_code"
    assert config.provider.in_use() == {"claude_code", "codex", "gemini"}


@pytest.mark.parametrize(
    "provider",
    [{"default": "aider"}, {"roles": {"reviewer": "aider"}}, {"roles": {"director": "aider"}}],
)
def test_aider_can_only_implement(provider):
    with pytest.raises(ValueError, match="only implement"):
        _config(**provider)


def test_run_budget_needs_providers_that_report_cost():
    with pytest.raises(ValueError, match="cannot be enforced"):
        CrewConfig.model_validate(
            {
                "project": {"name": "t"},
                "provider": {"roles": {"implementer": "codex"}},
                "execution": {"max_run_budget_usd": 5},
            }
        )
    CrewConfig.model_validate(  # Aider reports its cost
        {
            "project": {"name": "t"},
            "provider": {"roles": {"implementer": "aider"}},
            "execution": {"max_run_budget_usd": 5},
        }
    )


class _Named:
    def __init__(self, name: str, timeouts: list[int]) -> None:
        self.name = name
        self.seen = timeouts

    async def execute(self, request, *, timeout_seconds, **kwargs) -> AgentResult:
        self.seen.append(timeout_seconds)
        return AgentResult(output={"by": self.name})


async def test_router_sends_each_role_to_its_provider(tmp_path):
    seen: list[int] = []
    claude, other = _Named("claude_code", seen), _Named("codex", seen)
    router = RoleRouter(
        {
            Role.DIRECTOR: claude,
            Role.IMPLEMENTER: other,
            Role.REVIEWER: claude,
            Role.EVALUATOR: claude,
        },
        {Role.IMPLEMENTER: 77},
    )
    assert router.name == "claude_code+codex"
    result = await router.execute(make_request(Role.IMPLEMENTER, tmp_path), timeout_seconds=10)
    assert result.output == {"by": "codex"} and seen == [77]
    result = await router.execute(make_request(Role.DIRECTOR, tmp_path), timeout_seconds=10)
    assert result.output == {"by": "claude_code"} and seen == [77, 10]
    assert provider_name(router, Role.IMPLEMENTER) == "codex"
    assert provider_name(claude, Role.IMPLEMENTER) == "claude_code"
