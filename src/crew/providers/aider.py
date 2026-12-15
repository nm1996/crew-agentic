"""Aider provider adapter, Implementer only (D32).

Invocation (flags verified against Aider-AI/aider ``aider/args.py``, May 2026):

    aider --message-file <task> --yes-always
          --no-auto-commits --no-dirty-commits --no-gitignore
          --no-suggest-shell-commands --no-detect-urls --no-auto-lint --no-auto-test
          --no-check-update --no-show-release-notes --no-analytics
          --no-pretty --no-stream --no-fancy-input --no-restore-chat-history
          --env-file <null> --chat-history-file <tmp> --input-history-file <tmp>
          [--model MODEL] [--reasoning-effort E]

Aider edits files from one message and exits. It has no shell (shell suggestions,
linting and tests are off, so ``--yes-always`` only confirms file edits and adding
files to the chat), never commits (CREW commits), fetches no URLs and reads no
``.env`` file through ``--env-file``. Command-line flags take precedence over a
repository's ``.aider.conf.yml``; Aider still reads that file and
``.aider.model.settings.yml`` from the worktree (D32).

Aider cannot answer with a structured report, so CREW builds the Implementer
report from its output: the files it says it edited and its last words. The
report is a claim either way; CREW's own diff and test runs are the evidence.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

from crew.config.schema import AiderSettings
from crew.domain.enums import Role
from crew.domain.errors import ProviderError
from crew.providers.base import AgentRequest, AgentResult, ProcessStarted, Progress
from crew.providers.claude_code.parser import extract_json_object, is_usage_limit
from crew.providers.process import drop_nulls, resolve_executable, run_cli
from crew.security.redaction import redact

PRODUCT = "Aider"
PROGRESS_MAX_CHARS = 160
EFFORT = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
_APPLIED = re.compile(r"^Applied edit to (?P<path>.+?)\s*$")
_COST = re.compile(r"Cost: \$(?P<message>[\d.]+) message, \$(?P<session>[\d.]+) session")
_BANNER_PREFIXES = ("Tokens:", "Aider v", "Model:", "Git repo:", "Repo-map:")
_OUTPUT_NOTE = (
    "\n\n## Output\n\nEdit the files directly. When you are done, end your reply with a "
    "short plain-text summary of what you changed and anything left undone. Do not commit."
)


def build_argv(
    settings: AiderSettings, request: AgentRequest, command: list[str], tmp: Path
) -> list[str]:
    effective = settings.role_settings(request.role.value)
    argv = [
        *command,
        "--message-file",
        str(tmp / "task.md"),
        "--yes-always",
        "--no-auto-commits",
        "--no-dirty-commits",
        "--no-gitignore",
        "--no-suggest-shell-commands",
        "--no-detect-urls",
        "--no-auto-lint",
        "--no-auto-test",
        "--no-check-update",
        "--no-show-release-notes",
        "--no-analytics",
        "--no-pretty",
        "--no-stream",
        "--no-fancy-input",
        "--no-restore-chat-history",
        "--env-file",
        os.devnull,
        "--chat-history-file",
        str(tmp / "chat.md"),
        "--input-history-file",
        str(tmp / "input.txt"),
    ]
    if effective.model:
        argv += ["--model", effective.model]
    if effective.effort:
        argv += ["--reasoning-effort", EFFORT[effective.effort]]
    return argv


def task_text(request: AgentRequest) -> str:
    return f"{request.instructions}\n\n---\n\n{request.prompt}{_OUTPUT_NOTE}\n"


def report_from_output(lines: list[str]) -> dict[str, Any]:
    """The Implementer report: Aider's own JSON if it wrote one, else built from its output."""
    text = "\n".join(lines)
    try:
        parsed = drop_nulls(extract_json_object(text))
        if isinstance(parsed, dict) and parsed.get("summary"):
            return parsed
    except ProviderError:
        pass
    changed = []
    for line in lines:
        if (match := _APPLIED.match(line.strip())) and match["path"] not in changed:
            changed.append(match["path"])
    words = [line.strip() for line in lines if _is_prose(line)]
    summary = " ".join(words[-8:])[:2000] or (
        f"Edited {', '.join(changed)}" if changed else "Aider made no edits."
    )
    return {"summary": summary, "changed_files": changed}


def _is_prose(line: str) -> bool:
    text = line.strip()
    return bool(text) and not (
        _APPLIED.match(text) or _COST.search(text) or text.startswith(_BANNER_PREFIXES)
    )


def session_cost(lines: list[str]) -> float | None:
    cost = None
    for line in lines:
        if match := _COST.search(line):
            cost = float(match["session"])
    return cost


class AiderProvider:
    name = "aider"

    def __init__(self, settings: AiderSettings) -> None:
        self.settings = settings

    def resolve_command(self) -> list[str]:
        return resolve_executable(
            self.settings.executable,
            PRODUCT,
            "Install Aider (`python -m pip install aider-install && aider-install`) and set "
            "the API key for your model.",
        )

    async def execute(
        self,
        request: AgentRequest,
        *,
        timeout_seconds: int,
        on_process_start: ProcessStarted | None = None,
        on_progress: Progress | None = None,
    ) -> AgentResult:
        if request.role is not Role.IMPLEMENTER:
            raise ProviderError(
                f"Aider can only be the Implementer, not the {request.role.value}",
                kind="internal",
            )
        command = self.resolve_command()
        before = _aider_files(request.cwd)

        def on_line(line: str) -> None:
            if on_progress and (match := _APPLIED.match(line.strip())):
                on_progress(redact(f"Edit {match['path']}")[:PROGRESS_MAX_CHARS])

        try:
            with tempfile.TemporaryDirectory(prefix="crew-aider-") as tmp:
                (Path(tmp) / "task.md").write_text(task_text(request), "utf-8")
                run = await run_cli(
                    build_argv(self.settings, request, command, Path(tmp)),
                    product=PRODUCT,
                    cwd=request.cwd,
                    stdin_text="",
                    timeout_seconds=timeout_seconds,
                    on_line=on_line,
                    on_process_start=on_process_start,
                )
        finally:
            # Aider's repo-map cache and similar files must not end up in CREW's commit.
            for path in _aider_files(request.cwd) - before:
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)

        if run.returncode != 0:
            problem = run.stderr or redact("\n".join(run.lines[-20:]))
            if is_usage_limit(problem):
                raise ProviderError(
                    f"Aider: usage limit reached: {problem}"[:2000],
                    kind="rate_limited",
                    hint="Wait until the limit resets, then continue with `crew retry <run-id>`.",
                )
            raise ProviderError(
                f"Aider exited with code {run.returncode}: {problem or 'no output'}"[:2000],
                kind="process_error",
            )
        effective = self.settings.role_settings(request.role.value)
        return AgentResult(
            output=report_from_output(run.lines),
            raw_text=redact("\n".join(run.lines))[-100_000:],
            cost_usd=session_cost(run.lines),
            duration_seconds=run.duration_seconds,
            metadata={
                "exit_code": run.returncode,
                "models": [effective.model] if effective.model else [],
            },
        )


def _aider_files(cwd: Path) -> set[Path]:
    return {p for p in cwd.glob(".aider*") if p.name != ".aiderignore"}
