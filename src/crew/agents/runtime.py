"""Agent runtime: build a role request, invoke the provider, validate, record.

The runtime never advances workflow state. It returns a validated contract model
or raises :class:`ProviderError`; the orchestrator decides what that means.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from crew.agents.contracts import CONTRACTS, output_schema
from crew.config.schema import CrewConfig
from crew.context.collector import SECRET_GLOBS
from crew.domain.enums import ExecutionStatus, Role
from crew.domain.errors import BudgetExceededError, ProviderError
from crew.persistence.models import JsonMixin, Task
from crew.persistence.store import Store
from crew.providers.base import AgentProvider, AgentRequest, AgentResult, Capabilities
from crew.providers.router import provider_name
from crew.security.redaction import redact, redact_data

M = TypeVar("M", bound=BaseModel)

# (run id, role, task key, one-line description of what the agent is doing)
AgentProgress = Callable[[str, Role, str | None, str], None]

# Below this, a Claude execution cannot do useful work; treat the budget as spent.
MIN_EXECUTION_BUDGET_USD = 0.01


@cache
def role_instructions(role: Role) -> str:
    prompts = files("crew.agents") / "prompts"
    shared = (prompts / "shared.md").read_text(encoding="utf-8")
    specific = (prompts / f"{role.value}.md").read_text(encoding="utf-8")
    return f"{specific}\n\n{shared}"


def shell_rules_for(role: Role, config: CrewConfig) -> tuple[str, ...]:
    """Shell rules for the role, from the settings of the provider that runs it.

    Codex has no per-command rules (its sandbox is the boundary) and Aider has no
    shell, so both receive the Claude Code rules unused (D32).
    """
    claude = config.provider.claude_code
    if role is Role.IMPLEMENTER:
        rules = claude.implementer_bash_rules
    elif role is Role.REVIEWER:
        rules = claude.reviewer_bash_rules
    else:
        return ()
    if config.provider.for_role(role.value) == "gemini":
        rules = config.provider.gemini.shell_rules(role.value, rules)
    return tuple(rules)


def capabilities_for(role: Role, config: CrewConfig) -> Capabilities:
    deny = tuple(SECRET_GLOBS) + tuple(config.context.exclude)
    return Capabilities(
        can_edit_files=role is Role.IMPLEMENTER,
        bash_rules=shell_rules_for(role, config),
        deny_read_globs=deny,
    )


def _usage_fields(result: AgentResult) -> dict[str, Any]:
    meta = result.metadata
    models = meta.get("models") or []
    return {
        "num_turns": meta.get("num_turns"),
        "model": ",".join(models)[:120] or None,
        "usage_json": JsonMixin.dumps(meta["usage"]) if meta.get("usage") else None,
    }


class AgentRuntime:
    def __init__(
        self,
        store: Store,
        provider: AgentProvider,
        config: CrewConfig,
        permission_dir: Callable[[str], Path] | None = None,
        progress: AgentProgress | None = None,
    ) -> None:
        self.store = store
        self.provider = provider
        self.config = config
        self._permission_dir = permission_dir
        self._progress = progress

    def execution_budget(self, run_id: str, role: Role) -> float | None:
        """Spending cap for the next execution, or ``None`` when unlimited.

        Raises :class:`BudgetExceededError` once the run budget is used up. The
        remaining run budget is split between concurrent Implementers so that
        parallel executions cannot overspend it together.
        """
        per_call = self.config.provider.claude_code.max_budget_usd
        run_budget = self.config.execution.max_run_budget_usd
        if run_budget is None:
            return per_call
        spent = self.store.run_cost(run_id)
        remaining = run_budget - spent
        if remaining <= MIN_EXECUTION_BUDGET_USD:
            raise BudgetExceededError(
                f"run budget exhausted: ${spent:.2f} of ${run_budget:.2f} spent",
                hint="Raise execution.max_run_budget_usd, then `crew retry <run-id>`.",
            )
        if role is Role.IMPLEMENTER:
            remaining /= self.config.execution.max_implementers
        return min(per_call, remaining) if per_call else remaining

    async def invoke(
        self,
        role: Role,
        *,
        run_id: str,
        prompt: str,
        cwd: Path,
        cycle: int = 0,
        task: Task | None = None,
        execution_id: str | None = None,
    ) -> BaseModel:
        execution_id = execution_id or uuid.uuid4().hex[:16]
        budget = self.execution_budget(run_id, role)
        request = AgentRequest(
            role=role,
            instructions=role_instructions(role),
            prompt=prompt,
            cwd=cwd,
            capabilities=capabilities_for(role, self.config),
            output_schema=output_schema(role),
            run_id=run_id,
            execution_id=execution_id,
            task_key=task.key if task else None,
            max_budget_usd=budget,
            permission_dir=(
                self._permission_dir(run_id)
                if self._permission_dir and self.config.approvals.permission_prompts == "ask"
                else None
            ),
            permission_timeout_seconds=self.config.approvals.permission_timeout_seconds,
        )
        self.store.start_execution(
            run_id=run_id,
            role=role,
            provider=provider_name(self.provider, role),
            cwd=str(cwd),
            prompt=prompt,
            cycle=cycle,
            task=task,
            execution_id=execution_id,
        )

        try:
            result = await self.provider.execute(
                request,
                timeout_seconds=self.config.provider.claude_code.timeout_seconds,
                on_process_start=lambda pid, started: self.store.set_execution_pid(
                    execution_id, pid, started
                ),
                on_progress=(
                    (lambda text: progress(run_id, role, request.task_key, text))
                    if (progress := self._progress)
                    else None
                ),
            )
        except asyncio.CancelledError:
            self.store.finish_execution(execution_id, status=ExecutionStatus.CANCELLED)
            raise
        except ProviderError as exc:
            status = ExecutionStatus.TIMED_OUT if exc.kind == "timeout" else ExecutionStatus.FAILED
            self.store.finish_execution(execution_id, status=status, error=redact(exc.message))
            raise
        except Exception as exc:  # OSError from spawning, bugs in an adapter, ...
            self.store.finish_execution(
                execution_id, status=ExecutionStatus.FAILED, error=f"provider crashed: {exc!r}"
            )
            raise ProviderError(f"provider crashed: {exc!r}", kind="internal") from exc

        try:
            model = CONTRACTS[role].model_validate(result.output)
        except ValidationError as exc:
            message = f"{role.value} output failed schema validation: {exc.error_count()} error(s)"
            self.store.finish_execution(
                execution_id,
                status=ExecutionStatus.FAILED,
                error=f"{message}\n{exc}"[:20_000],
                raw_output=JsonMixin.dumps(redact_data(result.output))[:100_000],
                session_id=result.session_id,
                cost_usd=result.cost_usd,
                duration_seconds=result.duration_seconds,
                **_usage_fields(result),
            )
            raise ProviderError(message, kind="invalid_output") from exc

        self.store.finish_execution(
            execution_id,
            status=ExecutionStatus.SUCCEEDED,
            output_json=model.model_dump_json(),  # redacted structurally by the store
            raw_output=result.raw_text[:100_000],
            session_id=result.session_id,
            cost_usd=result.cost_usd,
            duration_seconds=result.duration_seconds,
            **_usage_fields(result),
        )
        return model
