"""OpenAI Codex CLI provider adapter (D32).

Invocation (flags verified against the ``codex exec`` source, openai/codex
``codex-rs/exec/src/cli.rs`` and ``codex-rs/utils/cli/src/shared_options.rs``, Dec 2026):

    codex exec --json --ephemeral --ignore-user-config --ignore-rules --color never
               --sandbox <read-only|workspace-write>
               -c approval_policy="never" -c sandbox_workspace_write.network_access=false
               --cd <worktree> [-m MODEL] [-c model_reasoning_effort="..."]
               --output-schema <file> -o <file> -
    (prompt on stdin)

Permission enforcement differs from Claude Code: Codex has no per-command allow
list. Read-only roles run in the ``read-only`` sandbox; Implementers in
``workspace-write``, which lets them write only inside the worktree, with the
network off. Approval requests are never answered (``approval_policy=never``), so
nothing escalates out of the sandbox. ``--ignore-user-config`` and
``--ignore-rules`` keep the developer's and the repository's Codex configuration,
MCP servers and execpolicy rules out. Codex does not deny reads of secret files
inside the sandbox; see D32.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

from crew.config.schema import CodexSettings, Effort
from crew.domain.errors import ProviderError
from crew.providers.base import AgentRequest, AgentResult, ProcessStarted, Progress
from crew.providers.claude_code.parser import extract_json_object, is_usage_limit
from crew.providers.process import drop_nulls, resolve_executable, run_cli
from crew.security.redaction import redact

PRODUCT = "Codex"
PROGRESS_MAX_CHARS = 160
# CREW effort names -> Codex `model_reasoning_effort` values.
EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"}
# Validation keywords that strict structured outputs may reject; CREW validates
# the result against the role contract itself.
_DROP_KEYWORDS = frozenset(
    {"default", "title", "minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum"}
)
_SKIP_KEYS = _DROP_KEYWORDS | {"properties"}


def strict_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Make a Pydantic JSON Schema acceptable to strict structured outputs.

    Every object lists all its properties as required and forbids extra ones;
    properties that were optional may be ``null`` instead. Results are passed
    through :func:`drop_nulls` so CREW's defaults apply again.
    """

    def convert(node: Any) -> Any:
        if isinstance(node, list):
            return [convert(item) for item in node]
        if not isinstance(node, dict):
            return node
        out = {k: convert(v) for k, v in node.items() if k not in _SKIP_KEYS}
        if isinstance(node.get("properties"), dict):  # property names are kept as they are
            out["properties"] = {name: convert(p) for name, p in node["properties"].items()}
        if out.get("type") == "object" and "properties" in out:
            required = set(node.get("required", []))
            props = out["properties"]
            for name, prop in props.items():
                if name not in required and not _allows_null(prop):
                    props[name] = {"anyOf": [prop, {"type": "null"}]}
            out["required"] = list(props)
            out["additionalProperties"] = False
        return out

    converted: dict[str, Any] = convert(schema)
    return converted


def _allows_null(prop: dict[str, Any]) -> bool:
    return any(option.get("type") == "null" for option in prop.get("anyOf", []))


def build_argv(
    settings: CodexSettings,
    request: AgentRequest,
    command: list[str],
    *,
    schema_file: Path,
    last_message_file: Path,
) -> list[str]:
    effective = settings.role_settings(request.role.value)
    argv = [
        *command,
        "exec",
        "--json",
        "--ephemeral",  # no session files: every execution starts clean
        "--ignore-user-config",  # developer config (MCP servers, sandbox defaults) stays out
        "--ignore-rules",  # user/project execpolicy rules cannot widen access
        "--color",
        "never",
        "--sandbox",
        "workspace-write" if request.capabilities.can_edit_files else "read-only",
        "-c",
        'approval_policy="never"',
        "-c",
        "sandbox_workspace_write.network_access=false",
        "--cd",
        str(request.cwd),
    ]
    if effective.model:
        argv += ["-m", effective.model]
    if effective.effort:
        argv += ["-c", f'model_reasoning_effort="{_effort(effective.effort)}"']
    argv += ["--output-schema", str(schema_file), "-o", str(last_message_file), "-"]
    return argv


def _effort(effort: Effort) -> str:
    return EFFORT[effort]


def prompt_text(request: AgentRequest) -> str:
    # Codex has no flag for extra system instructions; the role prompt leads the input.
    return f"{request.instructions}\n\n---\n\n{request.prompt}"


def describe_event(event: Any, cwd: str = "") -> str | None:
    """One line for a JSONL event worth showing (tool use, errors), else ``None``."""
    if not isinstance(event, dict):
        return None
    if event.get("type") == "error":
        return f"error: {event.get('message', '')}"[:PROGRESS_MAX_CHARS]
    if event.get("type") != "item.started" and event.get("type") != "item.completed":
        return None
    item = event.get("item")
    if not isinstance(item, dict):
        return None
    kind = item.get("type")
    if kind == "command_execution" and event["type"] == "item.started":
        text = "Shell " + " ".join(str(item.get("command", "")).split())
    elif kind == "file_change" and event["type"] == "item.completed":
        raw = item.get("changes")
        changes: list[Any] = raw if isinstance(raw, list) else []
        paths = [_short(str(c.get("path", "")), cwd) for c in changes if isinstance(c, dict)]
        text = "Edit " + ", ".join(paths)
    elif kind == "mcp_tool_call" and event["type"] == "item.started":
        text = f"Tool {item.get('server', '')}.{item.get('tool', '')}"
    elif kind == "web_search" and event["type"] == "item.started":
        text = f"WebSearch {item.get('query', '')}"
    else:
        return None
    return text[:PROGRESS_MAX_CHARS]


def _short(path: str, cwd: str) -> str:
    prefix = cwd.rstrip("/\\") + "/"
    return path[len(prefix) :] if cwd and path.replace("\\", "/").startswith(prefix) else path


class CodexProvider:
    name = "codex"

    def __init__(self, settings: CodexSettings) -> None:
        self.settings = settings

    def resolve_command(self) -> list[str]:
        return resolve_executable(
            self.settings.executable,
            PRODUCT,
            "Install the Codex CLI (`npm i -g @openai/codex`) and sign in with `codex login`.",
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
        usage: dict[str, int] = {}
        session: dict[str, str] = {}
        errors: list[str] = []
        cwd = str(request.cwd)

        def on_line(line: str) -> None:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return
            if not isinstance(event, dict):
                return
            if event.get("type") == "thread.started":
                session["id"] = str(event.get("thread_id", ""))
            elif event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
                for key, value in event["usage"].items():
                    if isinstance(value, int):
                        usage[key] = usage.get(key, 0) + value
            elif event.get("type") == "turn.failed":
                error = event.get("error")
                errors.append(str(error.get("message") if isinstance(error, dict) else error))
            if on_progress and (text := describe_event(event, cwd)):
                on_progress(redact(text))

        # Schema and answer files live outside the worktree, so they are never committed.
        with tempfile.TemporaryDirectory(prefix="crew-codex-") as tmp:
            schema_file = Path(tmp) / "schema.json"
            last_message = Path(tmp) / "answer.json"
            schema_file.write_text(json.dumps(strict_schema(request.output_schema)), "utf-8")
            argv = build_argv(
                self.settings,
                request,
                command,
                schema_file=schema_file,
                last_message_file=last_message,
            )
            run = await run_cli(
                argv,
                product=PRODUCT,
                cwd=request.cwd,
                stdin_text=prompt_text(request),
                timeout_seconds=timeout_seconds,
                on_line=on_line,
                on_process_start=on_process_start,
            )
            answer = last_message.read_text("utf-8") if last_message.is_file() else ""

        problem = redact("; ".join(errors)) or run.stderr
        if run.returncode != 0 or not answer.strip():
            if is_usage_limit(problem):
                raise ProviderError(
                    f"Codex usage limit reached: {problem}"[:2000],
                    kind="rate_limited",
                    hint="Wait until the limit resets, then continue with `crew retry <run-id>`.",
                )
            raise ProviderError(
                f"Codex CLI exited with code {run.returncode}: {problem or 'no output'}"[:2000],
                kind="process_error" if run.returncode != 0 else "empty_output",
            )
        output = drop_nulls(extract_json_object(answer))
        assert isinstance(output, dict)
        effective = self.settings.role_settings(request.role.value)
        return AgentResult(
            output=output,
            raw_text=redact(answer)[:100_000],
            session_id=session.get("id") or None,
            cost_usd=None,  # Codex reports tokens, not money (D32)
            duration_seconds=run.duration_seconds,
            metadata={
                "exit_code": run.returncode,
                "usage": usage,
                "models": [effective.model] if effective.model else [],
            },
        )
