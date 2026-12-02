"""What the stage mixins use from :class:`crew.orchestrator.engine.Orchestrator`.

The stages (implementation, integration, review, permissions) are mixins of the
Orchestrator. They inherit from :class:`StageHost` so the type checker knows the
attributes and methods the Orchestrator provides; at runtime it adds nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar

from crew.agents.runtime import AgentRuntime
from crew.config.schema import CrewConfig
from crew.domain.enums import Role, RunState
from crew.orchestrator.support import AskPermission, Notify, Project
from crew.persistence.models import Run
from crew.persistence.store import Store

T = TypeVar("T")
R = TypeVar("R")


class StageHost:
    p: Project
    store: Store
    config: CrewConfig
    runtime: AgentRuntime
    notify: Notify
    ask_permission: AskPermission | None
    _git_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None

    if TYPE_CHECKING:

        def _transition(
            self, run_id: str, to: RunState, message: str = "", **fields: Any
        ) -> Run: ...

        def _invoke(self, role: Role, run: Run, prompt: str, cwd: Any) -> Any: ...

        def _run_cancellable(self, run_id: str, coro: Coroutine[Any, Any, T]) -> T: ...

        def _run_dir(self, run: Run) -> Path: ...

        async def _git(self, fn: Callable[..., R], *args: Any) -> R: ...

        def _start_permission_broker(self, run_id: str) -> asyncio.Task[None] | None: ...

        async def _resolve_conflict(
            self,
            run: Run,
            path: Path,
            ref: str,
            files: list[str],
            reports: dict[str, Any],
            *,
            into: str,
        ) -> None: ...
