from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .errors import ContributionConflict, KernelError, ServiceConflict

if TYPE_CHECKING:
    from .host import Host


@dataclass
class Contribution:
    plugin_id: str
    point: str
    id: str
    label: str
    order: int = 100
    permission: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    value: Any = None
    contract: str | None = None

    @property
    def effective_contract(self) -> str:
        return self.contract or f"{self.point}@1"


class PluginContext:
    """Scoped context handed to one plugin (CONTRACTS-v1 C2.1).
    Everything registered here is cleaned up in reverse order when the plugin is disposed.
    """

    def __init__(self, host: Host, plugin_id: str, license_context: Any = None):
        self.host = host
        self.plugin_id = plugin_id
        self.license_context = license_context
        self._cleanups: list[Callable[[], Awaitable[None] | None]] = []
        self._disposers: list[Callable[[], None]] = []
        self._disposed: bool = False

    def _ensure_active(self) -> None:
        if self._disposed or getattr(self.host, "_stopped", False):
            raise KernelError(
                "plugin_context_disposed",
                f"PluginContext for {self.plugin_id!r} has been disposed",
                plugin_id=self.plugin_id,
            )

    def provide(self, name: str, service: Any) -> None:
        self._ensure_active()
        if name in self.host.services:
            owner = self.host.service_owners.get(name, "?")
            raise ServiceConflict(name, existing_owner=owner, new_owner=self.plugin_id)
        self.host.services[name] = service
        self.host.service_owners[name] = self.plugin_id

        def dispose() -> None:
            if self.host.services.get(name) is service:
                self.host.services.pop(name, None)
                self.host.service_owners.pop(name, None)

        self._disposers.append(dispose)
        self.host.emit("service.provided", plugin=self.plugin_id, service=name)

    def get(self, name: str) -> Any:
        try:
            return self.host.services[name]
        except KeyError as exc:
            raise LookupError(f"service {name!r} is not available") from exc

    def has(self, name: str) -> bool:
        return name in self.host.services

    def contribute(
        self,
        point: str,
        value: Any = None,
        *,
        id: str,
        label: str = "",
        order: int = 100,
        permission: str | None = None,
        data: dict[str, Any] | None = None,
        contract: str | None = None,
    ) -> None:
        self._ensure_active()
        for existing in self.host.contributions:
            if existing.point == point and existing.id == id:
                raise ContributionConflict(
                    point,
                    id,
                    existing_owner=existing.plugin_id,
                    new_owner=self.plugin_id,
                )

        item = Contribution(
            plugin_id=self.plugin_id,
            point=point,
            id=id,
            label=label,
            order=order,
            permission=permission,
            data=dict(data) if data else {},
            value=value,
            contract=contract or f"{point}@1",
        )
        self.host.contributions.append(item)

        # 内核只负责广播贡献点变化，不认识具体 point（mcp.tool 之类由上层订阅）。
        self.host._notify_contribution_added(item)

        def dispose() -> None:
            if item in self.host.contributions:
                self.host.contributions.remove(item)
                self.host._notify_contribution_removed(item)

        self._disposers.append(dispose)
        self.host.emit(
            "contribution.added",
            plugin=self.plugin_id,
            point=point,
            id=id,
            contract=item.effective_contract,
        )

    def effect(self, cleanup: Callable[[], Awaitable[None] | None]) -> None:
        self._ensure_active()
        self._cleanups.append(cleanup)

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self._ensure_active()
        unsub = self.host.on_event(event, handler, plugin_id=self.plugin_id)
        self._disposers.append(unsub)

    def emit(self, event: str, payload: Any = None, **fields: Any) -> None:
        if payload is not None:
            fields["payload"] = payload
        self.host.emit(event, plugin=self.plugin_id, **fields)

    async def waterfall(self, point: str, payload: Any) -> Any:
        return await self.host.waterfall(point, payload)

    async def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        errors: list[Exception] = []
        try:
            for cleanup in reversed(self._cleanups):
                try:
                    result = cleanup()
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:  # noqa: BLE001 - cleanup failure must not block others
                    errors.append(exc)
                    self.host.emit("plugin.cleanup.failed", plugin=self.plugin_id, reason=str(exc))
        finally:
            for disposer in reversed(self._disposers):
                try:
                    disposer()
                except Exception as exc:  # noqa: BLE001
                    errors.append(exc)
            self._cleanups.clear()
            self._disposers.clear()
        if errors:
            raise errors[0]


Context = PluginContext
