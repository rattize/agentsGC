"""Adapter boundary (mirror of ``contracts/interfaces/adapter.pyi``)."""

from __future__ import annotations

from typing import Literal, Mapping, Protocol

from studio.contracts.runtime import Emit, Plan, Result

LiteralHealth = Literal["ok", "degraded", "offline"]


class Adapter(Protocol):
    def describe(self) -> tuple[Mapping[str, object], ...]: ...

    async def health(self) -> LiteralHealth: ...

    async def load(self, plan: Plan) -> None: ...

    async def run(self, plan: Plan, emit: Emit) -> Result: ...

    async def cancel(self, fence: str) -> None: ...

    async def unload(self) -> None: ...
