"""Claude Code CLI provider adapter.

Invocation (flags verified against ``claude --help`` of CLI 2.1.x):

    claude -p --restricted --strict-mcp-config
           --permission-prompts none --permission-mode <dontAsk|acceptEdits>
           --no-session-persistence --exclude-dynamic-system-prompt-sections
           --output-format stream-json --verbose
           --tools <list> --allowedTools <list> [--disallowedTools <list>]
           [--model M] [--max-budget-usd N]
           --json-schema <schema> --append-system-prompt <role instructions>
    (prompt on stdin)

Permission enforcement:
* Read-only roles get only Read/Glob/Grep (plus scoped Bash rules for the
  Reviewer if configured) in ``dontAsk`` mode: anything not pre-approved is denied.
* Implementers additionally get Edit/Write in ``acceptEdits`` mode; Bash only via
  explicitly configured, scoped rules.
* ``--permission-prompts none`` means nobody can approve an escalation mid-run.
* ``--restricted`` (always on) confines file tools to the working directory,
  which is always a CREW-owned worktree, ignores user/project/local settings
  files (so repository hooks and permission rules cannot widen access) and
  refuses permission bypass. ``--strict-mcp-config`` keeps MCP servers out.
* ``--dangerously-skip-permissions`` / ``bypassPermissions`` are never used.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
from pathlib import Path

from crew.config.schema import ClaudeCodeSettings, role_settings
from crew.domain.enums import Role
from crew.domain.errors import ProviderError
from crew.providers.base import AgentRequest, AgentResult, ProcessStarted, Progress
from crew.providers.claude_code.parser import describe_event, is_usage_limit, parse_cli_output
from crew.security.redaction import redact
from crew.system.processes import (
    process_started_at,
    spawn_kwargs,
    terminate_tree,
    track_child,
)

READ_TOOLS = ("Read", "Glob", "Grep")
SHELL_TOOLS = ("PowerShell", "Bash") if os.name == "nt" else ("Bash",)
# Roles that may ask for extra shell permissions when approvals.permission_prompts=ask.
ASKING_ROLES = frozenset({Role.IMPLEMENTER, Role.REVIEWER})
EDIT_TOOLS = ("Edit", "Write")
MAX_CAPTURE_BYTES = 5_000_000


def build_argv(
    settings: ClaudeCodeSettings, request: AgentRequest, command: str | list[str]
) -> list[str]:
    """Build the CLI argument list.

    Security-relevant flags come first and free text (JSON schema, role prompt)
    last, so no quoting accident in a long free-text argument can ever cause a
    later security flag to be dropped.
    """
    caps = request.capabilities
    tools = list(READ_TOOLS)
    allowed = list(READ_TOOLS)
    if caps.can_edit_files:
        tools += EDIT_TOOLS
        allowed += EDIT_TOOLS
    if caps.bash_rules:
        for tool in ("Bash", "PowerShell"):
            if any(rule.startswith(f"{tool}(") for rule in caps.bash_rules):
                tools.append(tool)
        allowed += caps.bash_rules
    if request.permission_dir is not None and request.role in ASKING_ROLES:
        # Make the shell *available* but not pre-approved: every use outside the
        # rules goes through CREW's approval tool and the developer.
        for tool in SHELL_TOOLS:
            if tool not in tools:
                tools.append(tool)
    argv = [
        *([command] if isinstance(command, str) else command),
        "-p",
        "--restricted",  # confine file tools, ignore user/project settings, refuse bypass
        "--strict-mcp-config",  # no MCP servers from the developer's configuration
        *_permission_flags(request),
        "--permission-mode",
        "acceptEdits" if caps.can_edit_files else "dontAsk",
        "--no-session-persistence",
        # Every agent runs in a different worktree, so the cwd/git-status sections made
        # each system prompt unique and nothing was reused from the prompt cache. Moved
        # into the first user message, the shared prefix is cached across executions.
        "--exclude-dynamic-system-prompt-sections",
        # One JSON event per line: tool calls are reported while the agent works, and
        # the last line is the same result object `--output-format json` prints.
        # The CLI requires --verbose for stream-json in print mode.
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    # List options are joined into one value each and followed by another option,
    # so they cannot swallow other arguments.
    argv += ["--tools", ",".join(tools), "--allowedTools", ",".join(allowed)]
    if caps.deny_read_globs:
        argv += ["--disallowedTools", ",".join(f"Read({g})" for g in caps.deny_read_globs)]
    effective = role_settings(settings, request.role.value)
    if effective.model:
        argv += ["--model", effective.model]
    if effective.effort:
        argv += ["--effort", effective.effort]
    budget = request.max_budget_usd or settings.max_budget_usd
    if budget:
        argv += ["--max-budget-usd", f"{budget:.2f}"]
    argv += [
        "--json-schema",
        json.dumps(request.output_schema, separators=(",", ":")),
        "--append-system-prompt",
        request.instructions,
    ]
    return argv


_NPM_CLI_JS = Path("node_modules") / "@anthropic-ai" / "claude-code" / "cli.js"


def resolve_cli_command(executable: str) -> list[str]:
    if not executable.casefold().endswith((".cmd", ".bat", ".ps1")):
        return [executable]
    cli_js = Path(executable).parent / _NPM_CLI_JS
    node = shutil.which("node")
    if cli_js.is_file() and node:
        return [node, str(cli_js)]
    raise ProviderError(
        f"{executable} is a script shim that cannot be invoked safely",
        kind="not_installed",
        hint="Install the native Claude Code build (claude.exe), or make sure `node` is on "
        "PATH next to the npm package, then run `crew doctor`.",
    )


PERMISSION_TOOL = "mcp__crew__approve"


def _permission_flags(request: AgentRequest) -> list[str]:
    """Who answers permission prompts: nobody (deny), or CREW's MCP approval tool."""
    if request.permission_dir is None:
        return ["--permission-prompts", "none"]
    server = {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "crew.agents.permission_server"],
        "env": {
            "CREW_PERMISSION_DIR": str(request.permission_dir),
            "CREW_PERMISSION_TIMEOUT": str(request.permission_timeout_seconds),
            "CREW_RUN_ID": request.run_id,
            "CREW_EXECUTION_ID": request.execution_id,
            "CREW_ROLE": request.role.value,
        },
    }
    return [
        "--permission-prompts",
        "host",
        "--permission-prompt-tool",
        PERMISSION_TOOL,
        # The only MCP server agents get (--strict-mcp-config ignores all others).
        "--mcp-config",
        json.dumps({"mcpServers": {"crew": server}}, separators=(",", ":")),
    ]


def _child_env() -> dict[str, str]:
    # Claude Code needs its own auth/config variables; drop obvious unrelated secrets.
    drop_prefixes = ("AWS_SECRET", "GITHUB_TOKEN", "GH_TOKEN", "NPM_TOKEN", "PYPI_")
    return {k: v for k, v in os.environ.items() if not k.startswith(drop_prefixes)}


STREAM_CHUNK_BYTES = 64 * 1024


async def _read_events(
    stream: asyncio.StreamReader, cwd: str, on_progress: Progress | None
) -> tuple[str, str]:
    """Read ``stream-json`` lines; return (result line, all output kept for errors).

    Lines are split by hand so that one huge event (a tool result with a whole
    file) can be skipped instead of overflowing a ``readline`` limit.
    """
    result_line = ""
    kept: list[str] = []
    kept_bytes = 0
    buffer = b""
    overflow = False

    def handle(raw: bytes) -> None:
        nonlocal result_line, kept_bytes
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            return
        if kept_bytes < MAX_CAPTURE_BYTES:
            kept.append(line)
            kept_bytes += len(raw)
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if isinstance(event, dict) and event.get("type") == "result":
            result_line = line
        elif on_progress and (text := describe_event(event, cwd)):
            on_progress(redact(text))

    while chunk := await stream.read(STREAM_CHUNK_BYTES):
        buffer += chunk
        *lines, buffer = buffer.split(b"\n")
        for raw in lines:
            if overflow:  # tail of a line that was too long: drop it
                overflow = False
                continue
            handle(raw)
        if len(buffer) > MAX_CAPTURE_BYTES:
            buffer, overflow = b"", True
    if buffer and not overflow:
        handle(buffer)
    return result_line, "\n".join(kept)


class ClaudeCodeProvider:
    name = "claude_code"

    def __init__(self, settings: ClaudeCodeSettings) -> None:
        self.settings = settings

    def resolve_executable(self) -> str:
        path = shutil.which(self.settings.executable)
        if not path:
            raise ProviderError(
                f"Claude Code CLI '{self.settings.executable}' not found on PATH",
                kind="not_installed",
                hint="Install Claude Code (https://docs.claude.com/claude-code) and run "
                "`claude` once to authenticate, then `crew doctor`.",
            )
        return path

    def resolve_command(self) -> list[str]:
        """The argv prefix that starts the CLI.

        On Windows an npm install provides ``claude.cmd``, which CreateProcess
        runs through cmd.exe. cmd.exe re-parses the command line: it stops at the
        first newline (our system prompt has many) and interprets ``& | ^ %``.
        So a batch shim is never executed directly; it is resolved to
        ``node <package>/cli.js``, or refused with a clear error.
        """
        return resolve_cli_command(self.resolve_executable())

    async def execute(
        self,
        request: AgentRequest,
        *,
        timeout_seconds: int,
        on_process_start: ProcessStarted | None = None,
        on_progress: Progress | None = None,
    ) -> AgentResult:
        argv = build_argv(self.settings, request, self.resolve_command())
        started = time.monotonic()
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(request.cwd),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=_child_env(),
            limit=MAX_CAPTURE_BYTES,
            **spawn_kwargs(),  # own process group so the whole agent tree can be stopped
        )
        track_child(proc.pid)
        if on_process_start:
            on_process_start(proc.pid, process_started_at(proc.pid))
        assert proc.stdin and proc.stdout and proc.stderr  # all three are pipes

        async def talk() -> tuple[str, str, bytes]:
            async def feed() -> None:
                assert proc.stdin
                try:
                    proc.stdin.write(request.prompt.encode("utf-8"))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the CLI exited early; its exit code and stderr explain why
                finally:
                    proc.stdin.close()

            assert proc.stdout and proc.stderr
            _, (result, everything), err = await asyncio.gather(
                feed(),
                _read_events(proc.stdout, str(request.cwd), on_progress),
                proc.stderr.read(),
            )
            await proc.wait()
            return result, everything, err

        try:
            result_line, everything, stderr = await asyncio.wait_for(
                talk(), timeout=timeout_seconds
            )
        except TimeoutError:
            stopped = await terminate_tree(proc)
            raise ProviderError(
                f"Claude CLI timed out after {timeout_seconds}s"
                + ("" if stopped else " and could not be stopped"),
                kind="timeout",
            ) from None
        except asyncio.CancelledError:
            await terminate_tree(proc)
            raise
        await terminate_tree(proc)  # leftover tool subprocesses must not outlive the agent

        out_text = result_line or everything
        err_text = redact(stderr[-4000:].decode("utf-8", errors="replace")).strip()
        if proc.returncode != 0 and not out_text.strip():
            if is_usage_limit(err_text):
                raise ProviderError(
                    f"Claude usage limit reached: {err_text}"[:2000],
                    kind="rate_limited",
                    hint="Wait until the limit resets, then continue with `crew retry <run-id>`.",
                )
            raise ProviderError(
                f"Claude CLI exited with code {proc.returncode}: {err_text or 'no stderr'}",
                kind="process_error",
            )
        parsed = parse_cli_output(out_text)
        return AgentResult(
            output=parsed.output,
            raw_text=redact(parsed.result_text)[:100_000],
            session_id=parsed.session_id,
            cost_usd=parsed.cost_usd,
            duration_seconds=round(time.monotonic() - started, 3),
            metadata={
                "num_turns": parsed.num_turns,
                "exit_code": proc.returncode,
                "usage": parsed.usage,
                "models": parsed.models,
            },
        )
