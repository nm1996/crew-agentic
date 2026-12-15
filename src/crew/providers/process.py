"""Running an agent CLI as a child process: shared by the Codex, Gemini and Aider adapters.

The same rules as the Claude Code adapter: the process gets its own process group,
is tracked for recovery, gets the prompt on stdin, has its stdout read line by line
(a single overlong line is dropped instead of failing), and its whole process tree
is stopped on timeout, cancellation and normal exit.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from crew.domain.errors import ProviderError
from crew.providers.base import ProcessStarted
from crew.security.redaction import redact
from crew.system.processes import process_started_at, spawn_kwargs, terminate_tree, track_child

MAX_CAPTURE_BYTES = 5_000_000
STREAM_CHUNK_BYTES = 64 * 1024
STDERR_TAIL_BYTES = 4000

# Unrelated credentials the agent never needs. Each CLI keeps its own auth variables.
_DROP_ENV_PREFIXES = ("AWS_SECRET", "GITHUB_TOKEN", "GH_TOKEN", "NPM_TOKEN", "PYPI_")


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_DROP_ENV_PREFIXES)}
    env.update(extra or {})
    return env


def resolve_executable(executable: str, product: str, install_hint: str) -> list[str]:
    """Absolute path of the CLI; script shims are refused on Windows (see D6)."""
    path = shutil.which(executable)
    if not path:
        raise ProviderError(
            f"{product} CLI '{executable}' not found on PATH",
            kind="not_installed",
            hint=f"{install_hint} Then run `crew doctor`.",
        )
    if os.name == "nt" and path.casefold().endswith((".cmd", ".bat", ".ps1")):
        # cmd.exe re-parses the command line (newlines, & | ^ %); never run a shim.
        raise ProviderError(
            f"{path} is a script shim that cannot be invoked safely",
            kind="not_installed",
            hint=f"Point the {product} executable setting at the real program (.exe).",
        )
    return [path]


@dataclass
class CliRun:
    returncode: int
    lines: list[str]  # stdout lines kept (bounded), already decoded
    stderr: str  # redacted tail
    duration_seconds: float


async def _read_lines(stream: asyncio.StreamReader, on_line: Callable[[str], None]) -> list[str]:
    kept: list[str] = []
    kept_bytes = 0
    buffer = b""
    overflow = False

    def handle(raw: bytes) -> None:
        nonlocal kept_bytes
        line = raw.decode("utf-8", errors="replace").rstrip("\r")
        if kept_bytes < MAX_CAPTURE_BYTES:
            kept.append(line)
            kept_bytes += len(raw)
        on_line(line)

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
    return kept


async def run_cli(
    argv: list[str],
    *,
    product: str,
    cwd: Path,
    stdin_text: str,
    timeout_seconds: int,
    on_line: Callable[[str], None],
    env: dict[str, str] | None = None,
    on_process_start: ProcessStarted | None = None,
) -> CliRun:
    loop = asyncio.get_running_loop()
    started = loop.time()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env if env is not None else child_env(),
        limit=MAX_CAPTURE_BYTES,
        **spawn_kwargs(),  # own process group so the whole agent tree can be stopped
    )
    track_child(proc.pid)
    if on_process_start:
        on_process_start(proc.pid, process_started_at(proc.pid))
    assert proc.stdin and proc.stdout and proc.stderr  # all three are pipes

    async def feed() -> None:
        assert proc.stdin
        try:
            proc.stdin.write(stdin_text.encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass  # the CLI exited early; its exit code and stderr explain why
        finally:
            proc.stdin.close()

    async def talk() -> tuple[list[str], bytes]:
        assert proc.stdout and proc.stderr
        _, lines, err = await asyncio.gather(
            feed(), _read_lines(proc.stdout, on_line), proc.stderr.read()
        )
        await proc.wait()
        return lines, err

    try:
        lines, stderr = await asyncio.wait_for(talk(), timeout=timeout_seconds)
    except TimeoutError:
        stopped = await terminate_tree(proc)
        raise ProviderError(
            f"{product} CLI timed out after {timeout_seconds}s"
            + ("" if stopped else " and could not be stopped"),
            kind="timeout",
        ) from None
    except asyncio.CancelledError:
        await terminate_tree(proc)
        raise
    await terminate_tree(proc)  # leftover tool subprocesses must not outlive the agent
    return CliRun(
        returncode=proc.returncode if proc.returncode is not None else -1,
        lines=lines,
        stderr=redact(stderr[-STDERR_TAIL_BYTES:].decode("utf-8", errors="replace")).strip(),
        duration_seconds=round(loop.time() - started, 3),
    )


def drop_nulls(value: object) -> object:
    """Remove ``null`` members from objects, recursively.

    Strict structured-output modes make every property required and let optional
    ones be ``null``; CREW's contracts treat a missing key as "use the default".
    """
    if isinstance(value, dict):
        return {k: drop_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_nulls(v) for v in value]
    return value


def schema_prompt(schema: dict[str, object]) -> str:
    """Output instructions for CLIs that cannot enforce a JSON Schema themselves."""
    return (
        "\n\n## Output format\n\n"
        "When you are done, reply with exactly one JSON object and nothing else (no prose, "
        "no Markdown fence). It must validate against this JSON Schema:\n\n"
        + json.dumps(schema, separators=(",", ":"))
    )
