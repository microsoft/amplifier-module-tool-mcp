"""Native adapter methods over the same shared connection, never a second client."""
import asyncio

from .connection import ConnectionClosed, InputRequired


class NativeFeatures:
    @property
    def source_binding(self):
        self._require_configuration()
        return self._connection.source_binding

    async def _feature(self, method, *args, **kwargs):
        if self._retired or not self.is_connected:
            raise ConnectionClosed("Connect explicitly before using an MCP feature")
        self._require_configuration()
        guard = kwargs.pop("dispatch_guard", None)
        connection = self._connection
        def current():
            if self._connection is not connection or self._retired:
                raise ConnectionClosed("Native MCP connection changed")
            self._require_configuration()
            if guard:
                guard()
        return await getattr(connection, method)(*args, dispatch_guard=current, **kwargs)

    async def invoke_tool(self, name, arguments, **options):
        return await self._feature("invoke_tool", name, arguments, **options)

    async def invoke_resource(self, uri, **options):
        return await self._feature("invoke_resource", uri, **options)

    async def invoke_prompt(self, name, arguments=None, **options):
        return await self._feature("invoke_prompt", name, arguments or {}, **options)

    async def resume(self, continuation_id, input_responses, **options):
        return await self._feature("resume", continuation_id, input_responses, **options)

    async def resolve_inputs(self, pending, *, context):
        self._require_configuration()
        return await self._connection.resolve_inputs(pending, context=context)

    def abandon(self, continuation_id, *, context):
        self._require_configuration()
        return self._connection.abandon(continuation_id, context=context)

    async def task_get(self, handle_id, **options):
        return await self._feature("task_get", handle_id, **options)

    async def task_update(self, handle_id, responses, **options):
        return await self._feature("task_update", handle_id, responses, **options)

    async def task_cancel(self, handle_id, **options):
        return await self._feature("task_cancel", handle_id, **options)

    def known_tasks(self, *, context):
        self._require_configuration()
        return self._connection.known_tasks(context=context)

    def export_task(self, handle_id, *, context):
        self._require_configuration()
        return self._connection.export_task(handle_id, context=context)

    def restore_task(self, saved, *, context, handlers=None):
        self._require_configuration()
        return self._connection.restore_task(saved, context=context, handlers=handlers)

    async def subscribe(self, options, callback, **kwargs):
        return await self._feature("subscribe", options, callback, **kwargs)

    @property
    def skills_supported(self):
        return bool(self.is_connected and self._connection.skills_supported)

    def skills_capabilities(self):
        self._require_configuration()
        return self._connection.skills_capabilities()

    def observed_skill(self, uri):
        self._require_configuration()
        return self._connection.observed_skill(uri)

    def observed_skill_versions(self, uri):
        self._require_configuration()
        return self._connection.observed_skill_versions(uri)

    async def skills_list(self, **options):
        return await self._feature("skills_list", **options)

    async def skills_get(self, uri, **options):
        return await self._feature("skills_get", uri, **options)

    async def skills_read_resource(self, uri, **options):
        return await self._feature("skills_read_resource", uri, **options)

    async def skills_directory_read(self, uri, **options):
        return await self._feature("skills_directory_read", uri, **options)

    @property
    def tasks_supported(self):
        return bool(self.is_connected and self._connection.tasks_supported)

    @property
    def events_supported(self):
        return bool(self.is_connected and self._connection.events_supported)

    async def events_list(self, **options):
        return await self._feature("events_list", **options)

    async def events_poll(self, name, arguments, **options):
        return await self._feature("events_poll", name, arguments, **options)

    async def events_stream(self, name, arguments, callback, **options):
        return await self._feature("events_stream", name, arguments, callback, **options)

    async def events_watch_poll(self, name, arguments, callback, **options):
        return await self._feature("events_watch_poll", name, arguments, callback, **options)

    async def events_reconnect(self, stream, name, arguments, callback, **options):
        self._require_configuration()
        return await self._connection.events_reconnect(stream, name, arguments, callback, **options)

    async def _native_interaction(self, method, *args):
        """Only an injected host handler may choose to fulfill and resume inputs."""
        import uuid
        context = self.interaction_context + ":" + uuid.uuid4().hex
        timeout = self.read_timeout_seconds or 60
        async with asyncio.timeout(timeout):
            result = await self._feature(method, *args, context=context,
                                         handlers=self.interaction_handlers, timeout=timeout)
            while result.kind == "input_required":
                responses = await self.resolve_inputs(result.pending, context=context)
                if responses is None:
                    error = InputRequired("MCP input deferred; resume this invocation explicitly")
                    error.pending = result.pending
                    raise error
                result = await self.resume(result.pending.continuation_id, responses,
                                           context=context, timeout=timeout)
            return result.result


class UnavailableSkillsPolicy:
    """Safe consultation without claiming arbitrary-tool or child enforcement.

    A host with actual dispatch/context propagation supplies mcp.skills_policy.
    Core capability registration alone cannot establish that enforcement.
    """
    async def observe(self, server, entry, binding):
        return None

    async def check(self, server, skill_uri, binding, resource_uri):
        # Discovery/raw verification does not activate remote instructions. The
        # loader withholds the verified body until activate succeeds.
        return None

    async def activate(self, server, entry, binding):
        raise ValueError("Native MCP skill activation requires host execution and child-context policy enforcement")

    async def invalidate(self, server, skill_uri, binding):
        return None
