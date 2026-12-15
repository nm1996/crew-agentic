"""One provider per role: e.g. a Claude Director and Reviewer with Codex Implementers (D32)."""

from __future__ import annotations

from collections.abc import Mapping

from crew.domain.enums import Role
from crew.providers.base import AgentProvider, AgentRequest, AgentResult, ProcessStarted, Progress


class RoleRouter:
    """Sends each request to the provider configured for its role."""

    def __init__(
        self,
        providers: Mapping[Role, AgentProvider],
        timeouts: Mapping[Role, int],
        name: str | None = None,
    ) -> None:
        self.providers = dict(providers)
        self.timeouts = dict(timeouts)
        self.name = name or "+".join(sorted({p.name for p in self.providers.values()}))

    def name_for(self, role: Role) -> str:
        return self.providers[role].name

    async def execute(
        self,
        request: AgentRequest,
        *,
        timeout_seconds: int,
        on_process_start: ProcessStarted | None = None,
        on_progress: Progress | None = None,
    ) -> AgentResult:
        return await self.providers[request.role].execute(
            request,
            timeout_seconds=self.timeouts.get(request.role, timeout_seconds),
            on_process_start=on_process_start,
            on_progress=on_progress,
        )


def provider_name(provider: AgentProvider, role: Role) -> str:
    """The name recorded for an execution: the provider that actually runs the role."""
    return provider.name_for(role) if isinstance(provider, RoleRouter) else provider.name
