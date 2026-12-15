"""Google Gemini CLI provider adapter (D32).

Invocation (flags verified against google-gemini/gemini-cli ``docs/cli/cli-reference.md``,
``docs/cli/headless.md`` and ``docs/reference/policy-engine.md``, Dec 2026):

    gemini --output-format stream-json --approval-mode default
           --admin-policy <crew policy file> [--sandbox] [-m MODEL]
           -p "<short instruction>"
    (role instructions, task and output schema on stdin; -p is appended to stdin)

Permission enforcement: CREW writes an admin-tier policy for every execution
(admin policies override user and workspace policies). It denies every tool by
default — including MCP, web search and web fetch — and allows only the read
tools, file edits for Implementers, and the role's configured shell rules
(``Bash(cmd:*)`` becomes ``commandPrefix = "cmd"``). Reads of secret files are
denied by name. In headless mode anything that would ask the user is denied.
CREW never passes ``--skip-trust`` or ``yolo``.

Gemini CLI cannot enforce a JSON Schema, so the schema is part of the prompt and
the answer is parsed and validated against the role contract like any other.
"""

from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path
from typing import Any

from crew.config.schema import GeminiSettings
from crew.domain.errors import ProviderError
from crew.providers.base import AgentRequest, AgentResult, Capabilities, ProcessStarted, Progress
from crew.providers.claude_code.parser import extract_json_object, is_usage_limit
from crew.providers.process import drop_nulls, resolve_executable, run_cli, schema_prompt
from crew.security.redaction import redact

PRODUCT = "Gemini"
PROGRESS_MAX_CHARS = 160
READ_TOOLS = ("read_file", "read_many_files", "glob", "grep_search", "list_directory")
EDIT_TOOLS = ("write_file", "replace")
PATH_TOOLS = {"read_file": "file_path", "write_file": "file_path", "replace": "file_path"}


def _toml_str(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid TOML basic string


def _rule(tool: str | tuple[str, ...], decision: str, priority: int, **extra: str) -> str:
    names = tool if isinstance(tool, tuple) else (tool,)
    lines = [
        "[[rule]]",
        f"toolName = [{', '.join(_toml_str(n) for n in names)}]",
        f"decision = {_toml_str(decision)}",
        f"priority = {priority}",
    ]
    lines += [f"{key} = {_toml_str(value)}" for key, value in extra.items()]
    return "\n".join(lines) + "\n"


def _glob_to_re2(glob: str) -> str:
    """A secret-file glob such as ``**/*.pem`` as an RE2 fragment for one file name."""
    name = glob.removeprefix("**/")
    out = []
    for char in name:
        if char == "*":
            out.append(r'[^"/\\]*')
        elif char == "?":
            out.append(r'[^"/\\]')
        else:
            out.append(re.escape(char))
    return "".join(out)


def shell_prefixes(bash_rules: tuple[str, ...]) -> list[str]:
    """``Bash(uv run pytest:*)`` -> ``uv run pytest``.

    Exact-command rules and ``PowerShell(...)`` rules have no Gemini equivalent and
    are left out, so they grant nothing.
    """
    prefixes = []
    for rule in bash_rules:
        if rule.startswith("Bash(") and rule.endswith(":*)"):
            prefix = rule[len("Bash(") : -len(":*)")].strip()
            if prefix:
                prefixes.append(prefix)
    return prefixes


def policy_toml(caps: Capabilities) -> str:
    rules = [
        # Everything not allowed below is denied, and hidden from the model.
        _rule("*", "deny", 1),
        _rule(READ_TOOLS, "allow", 10),
    ]
    if caps.can_edit_files:
        rules.append(_rule(EDIT_TOOLS, "allow", 10))
    rules += [
        _rule("run_shell_command", "allow", 20, commandPrefix=prefix)
        for prefix in shell_prefixes(caps.bash_rules)
    ]
    if caps.deny_read_globs:
        names = "|".join(_glob_to_re2(g) for g in caps.deny_read_globs)
        # Any path argument whose file name looks like a secret.
        pattern = rf'"(?:[^"]*[/\\])?(?:{names})"'
        rules.append(_rule(READ_TOOLS, "deny", 50, argsPattern=pattern))
    return "\n".join(rules)


def build_argv(
    settings: GeminiSettings, request: AgentRequest, command: list[str], policy: Path
) -> list[str]:
    effective = settings.role_settings(request.role.value)
    argv = [
        *command,
        "--output-format",
        "stream-json",
        "--approval-mode",
        "default",  # with the policy below; never yolo
        "--admin-policy",
        str(policy),
    ]
    if settings.sandbox:
        argv.append("--sandbox")
    if effective.model:
        argv += ["-m", effective.model]
    argv += ["-p", "Follow the instructions above and answer with the JSON object only."]
    return argv


def prompt_text(request: AgentRequest) -> str:
    return (
        f"{request.instructions}\n\n---\n\n{request.prompt}"
        + schema_prompt(request.output_schema)
        + "\n\n"
    )


def describe_event(event: Any, cwd: str = "") -> str | None:
    if not isinstance(event, dict):
        return None
    if event.get("type") == "error":
        return f"{event.get('severity', 'error')}: {event.get('message', '')}"[:PROGRESS_MAX_CHARS]
    if event.get("type") != "tool_use":
        return None
    tool = str(event.get("tool_name", "tool"))
    raw = event.get("parameters")
    params: dict[str, Any] = raw if isinstance(raw, dict) else {}
    if tool in PATH_TOOLS:
        detail = _short(str(params.get(PATH_TOOLS[tool], "")), cwd)
    elif tool == "run_shell_command":
        detail = " ".join(str(params.get("command", "")).split())
    elif tool in ("glob", "grep_search"):
        detail = str(params.get("pattern", ""))
    else:
        detail = ""
    return f"{tool} {detail}".strip()[:PROGRESS_MAX_CHARS]


def _short(path: str, cwd: str) -> str:
    prefix = cwd.rstrip("/\\") + "/"
    return path[len(prefix) :] if cwd and path.replace("\\", "/").startswith(prefix) else path


class GeminiProvider:
    name = "gemini"

    def __init__(self, settings: GeminiSettings) -> None:
        self.settings = settings

    def resolve_command(self) -> list[str]:
        return resolve_executable(
            self.settings.executable,
            PRODUCT,
            "Install Gemini CLI (`npm i -g @google/gemini-cli`) and sign in by running `gemini`.",
        )

    async def execute(
        self,
        request: AgentRequest,
        *,
        timeout_seconds: int,
        on_process_start: ProcessStarted | None = None,
        on_progress: Progress | None = None,
    ) -> AgentResult:
        command = self.resolve_command()
        answer: list[str] = []
        meta: dict[str, Any] = {"usage": {}, "models": []}
        errors: list[str] = []
        cwd = str(request.cwd)

        def on_line(line: str) -> None:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return
            kind = event.get("type")
            if kind == "init":
                meta["session_id"] = event.get("session_id")
                if event.get("model"):
                    meta["models"] = [str(event["model"])]
            elif kind == "message" and event.get("role") == "assistant":
                if not event.get("delta"):
                    answer.clear()  # a complete message replaces streamed chunks
                answer.append(str(event.get("content", "")))
            elif kind == "result":
                raw_stats = event.get("stats")
                stats: dict[str, Any] = raw_stats if isinstance(raw_stats, dict) else {}
                meta["usage"] = {
                    k: v
                    for k, v in stats.items()
                    if k in ("input_tokens", "output_tokens", "cached", "total_tokens")
                    and isinstance(v, int)
                }
                models = stats.get("models")
                if isinstance(models, dict) and models:
                    meta["models"] = sorted(models)
                if event.get("status") == "error":
                    error = event.get("error")
                    errors.append(str(error.get("message") if isinstance(error, dict) else error))
            if on_progress and (text := describe_event(event, cwd)):
                on_progress(redact(text))

        # The policy lives outside the worktree, so the agent cannot edit it.
        with tempfile.TemporaryDirectory(prefix="crew-gemini-") as tmp:
            policy = Path(tmp) / "crew-policy.toml"
            policy.write_text(policy_toml(request.capabilities), "utf-8")
            run = await run_cli(
                build_argv(self.settings, request, command, policy),
                product=PRODUCT,
                cwd=request.cwd,
                stdin_text=prompt_text(request),
                timeout_seconds=timeout_seconds,
                on_line=on_line,
                on_process_start=on_process_start,
            )

        text = "".join(answer).strip()
        problem = redact("; ".join(errors)) or run.stderr
        if run.returncode != 0 or not text:
            if is_usage_limit(problem):
                raise ProviderError(
                    f"Gemini usage limit reached: {problem}"[:2000],
                    kind="rate_limited",
                    hint="Wait until the limit resets, then continue with `crew retry <run-id>`.",
                )
            hint = None
            if "untrusted" in problem.casefold():
                hint = (
                    "Gemini CLI folder trust is on and the CREW worktree is not trusted. Trust "
                    "the repository folder in Gemini CLI if you accept its .gemini/ settings."
                )
            raise ProviderError(
                f"Gemini CLI exited with code {run.returncode}: {problem or 'no answer'}"[:2000],
                kind="process_error" if run.returncode != 0 else "empty_output",
                hint=hint,
            )
        output = drop_nulls(extract_json_object(text))
        assert isinstance(output, dict)
        return AgentResult(
            output=output,
            raw_text=redact(text)[:100_000],
            session_id=meta.get("session_id"),
            cost_usd=None,  # Gemini CLI reports tokens, not money (D32)
            duration_seconds=run.duration_seconds,
            metadata={
                "exit_code": run.returncode,
                "usage": meta["usage"],
                "models": meta["models"],
            },
        )
