"""Own polling tasks for explicit, trusted, module-level subscriptions."""

from __future__ import annotations

import asyncio
from typing import Any

from .approval_binding import digest


def _label(value: Any) -> bool:
    return isinstance(value, str) and 0 < len(value) <= 256 and value.isprintable()


class _CheckpointHooks:
    """Core's ordinary 'continue' can mean 'no handler' or a swallowed error."""

    def __init__(self, hooks):
        self.hooks = hooks

    async def emit(self, name, envelope):
        result = await self.hooks.emit(name, envelope)
        # Only a trusted handler can add this top-level receipt. Server fields
        # are nested under `data` and never merged into the host envelope.
        return (
            result.action in ("continue", "modify")
            and isinstance(result.data, dict)
            and result.data.get("mcp_event_handled") is True
        )


class EventRuntime:
    def __init__(self, config: dict):
        entries = config.get("event_subscriptions", [])
        if not isinstance(entries, list) or len(entries) > 32:
            raise ValueError("event_subscriptions must be a list with at most 32 entries")
        self.subscriptions = []
        self.servers: set[str] = set()
        self.tasks: list[asyncio.Task] = []
        if not entries:
            return
        from .event_observer import EventSubscription

        unique = set()
        for entry in entries:
            if (
                not isinstance(entry, dict)
                or entry.keys() - {"server", "name", "arguments", "min_poll_ms", "checkpoint_scope"}
                or not _label(entry.get("server"))
                or not _label(entry.get("name"))
                or not isinstance(entry.get("arguments"), dict)
                or ("checkpoint_scope" in entry and not _label(entry["checkpoint_scope"]))
            ):
                raise ValueError("Invalid Events subscription: expected server, name and arguments")
            sub = EventSubscription(**{k: v for k, v in entry.items() if k != "checkpoint_scope"})
            selection = (sub.server, sub.name, digest(sub.arguments))
            if selection in unique:
                raise ValueError("Duplicate Events subscription")
            unique.add(selection)
            self.subscriptions.append((sub, entry.get("checkpoint_scope")))
            self.servers.add(sub.server)

    def start(self, clients: dict, coordinator) -> None:
        """Start only after all tool mounts have succeeded; never discover by label alone."""
        for sub, scope in self.subscriptions:
            self.tasks.append(asyncio.create_task(
                self._run(clients.get(sub.server), sub, scope, coordinator),
                name=f"mcp-event:{sub.server}:{sub.name}",
            ))

    async def _run(self, client, sub, scope, coordinator):
        reason = "server_unavailable"
        if client is not None:
            try:
                session = client.bind_events()
            except ValueError:
                reason = "extension_unavailable"
            else:
                store = key = None
                if scope is not None:
                    store = coordinator.get_capability("mcp.event_checkpoints")
                    try:
                        identity = session.checkpoint_identity()
                    except ValueError:
                        identity = None
                    if identity and all(callable(getattr(store, k, None)) for k in ("load", "save", "clear")):
                        key = digest(["events/poll:v1", scope, identity, sub.server, sub.name, sub.arguments])
                    else:
                        reason = "checkpoint_unavailable"
                if scope is None or key is not None:
                    from .event_observer import observe

                    hooks = coordinator.hooks if store is None else _CheckpointHooks(coordinator.hooks)
                    report = await observe(sub, session, hooks, checkpoint=store, checkpoint_key=key)
                    # Never deliver stale bytes. The local status view still
                    # needs a stop signal when a transport loses its binding.
                    if report["reason"] in {"session_stale", "session_check_failed"}:
                        await coordinator.hooks.emit("mcp:event", report)
                    return
        await coordinator.hooks.emit("mcp:event", {
            **sub.envelope("terminated"), "state": "stopped", "reason": reason,
        })

    async def stop(self) -> None:
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        self.tasks.clear()