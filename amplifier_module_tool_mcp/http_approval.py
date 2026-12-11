"""Bind optional approval to a queued RPC and the HTTP request actually sent.

The SDK owns serialization, authentication and network transport. Its private
HTTP client runs our request hook after authentication and request construction,
immediately before handing that request to the transport. A captured queue entry
survives the SDK's task boundary, but never the original call's cancellation.
There is no durable policy or automatic retry here.
"""

import asyncio
import importlib
import json
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from .approval_binding import digest, request_digest, require_current

_CALL = ContextVar("mcp_http_approval_call", default=None)
_REQUEST_APPROVAL = "amplifier.mcp.approval_send"
# JSON-RPC implementation-defined server error, outside MCP's reserved
# -32020..-32099 range and SDK transport codes -32000/-32001. The synthetic
# HTTP response additionally records local origin in its extensions.
LOCAL_APPROVAL_REFUSED = -32010


class HTTPApprovalRefused(ValueError):
    """This individual HTTP send was refused locally before transport dispatch."""


def _wire(request, *, authenticated=True):
    headers = {}
    for key, value in request.headers.raw:
        if not authenticated and key.decode("latin1").lower() in ("authorization", "cookie"):
            continue
        # Header names are case-insensitive; duplicate value order can affect
        # authorization and must not be sorted away.
        headers.setdefault(key.decode("latin1").lower(), []).append(
            value.decode("latin1")
        )
    return digest(
        {
            "method": request.method,
            "url": str(request.url),
            "headers": headers,
            "body": request.content.decode("utf-8"),
        }
    )


def _parameter_headers(session):
    maps = getattr(session, "_x_mcp_header_maps", {})
    if type(maps) is not dict:
        raise ValueError("Unsupported MCP parameter-header registry")
    result = {}
    for name, mapping in maps.items():
        if type(name) is not str or type(mapping) is not dict:
            raise ValueError("Unsupported MCP parameter-header mapping")
        rows = []
        for path, header in mapping.items():
            if (
                type(path) is not tuple
                or not all(type(part) is str for part in path)
                or type(header) is not str
            ):
                raise ValueError("Unsupported MCP parameter-header path")
            rows.append([list(path), header])
        result[name] = sorted(rows)
    return result


@dataclass(eq=False)
class _Call:
    guard: object
    session: object
    tool: str
    arguments: str
    approval: object
    before_send: object = None
    active: bool = True
    queued: bool = False
    request_ids: set = field(default_factory=set)
    method: str = "tools/call"
    parameters: str | None = None
    continuation: bool = False


class HTTPApprovalGuard:
    """Connection-local, bounded by active calls; holds no reusable rules."""

    def __init__(self, client, http):
        self.client = client
        self.http = http
        self.configuration = digest(client._approval_configuration())
        self.session = None
        self.pending = {}
        # Only queued ordinary SDK requests may bypass explicit-call binding.
        # A withdrawn explicit request never becomes an ordinary request. This
        # finite registry holds IDs only; eviction refuses rather than sends.
        self.ordinary = OrderedDict()
        self.hook = self.before_send
        self.transport = AuthorizedHTTPClient(http, self)
        # This HTTP client is private to this connection. Keep existing SDK
        # defaults (timeouts, TLS, proxies and ordinary redirects) unchanged.
        http.event_hooks["request"].append(self.hook)

    def _session_id(self):
        get_id = getattr(self.client, "_get_session_id", None)
        return get_id() if get_id is not None else None

    def authorization_state(self):
        request = self.http.build_request("POST", self.client.url, json={})
        return digest([request.headers.get("authorization"), request.headers.get("cookie"),
                       type(self.http.auth).__qualname__ if self.http.auth is not None else None])

    def describe(self):
        client = self.client
        if (
            not client.is_connected
            or client._retired
            or self.session is None
            or client.session is not self.session
            or not client.protocol_version
            or digest(client._approval_configuration()) != self.configuration
        ):
            raise ValueError("The HTTP approval connection is no longer current")
        # Custom auth flows can send additional requests or consult mutable
        # external authority. They need their own trusted binding contract.
        if self.http.auth is not None or self.http.event_hooks["request"] != [
            self.hook
        ]:
            raise ValueError("The HTTP authorization pipeline is unsupported")
        request = self.http.build_request("POST", client.url, json={})
        if request.url.username or request.url.password:
            raise ValueError("URL credential authorization is unsupported")
        # SDK parameter-header mappings affect gateway authorization. Bind the
        # actual session cache as well as the wrapper's discovered tool schema.
        return {
            "version": 1,
            "httpSendAuthorization": 1,
            "key": digest(
                {
                    "configuration": self.configuration,
                    "protocol": client.protocol_version,
                    "request": _wire(request),
                    "parameterHeaders": _parameter_headers(self.session),
                }
            ),
        }

    @contextmanager
    def call(self, tool, arguments, approval, *, before_send=None, continuation=False):
        call = _Call(
            self, self.client.session, tool, request_digest(arguments), approval, before_send
        )
        call.continuation = continuation
        token = _CALL.set(call)
        try:
            yield
        finally:
            call.active = False
            for request_id in call.request_ids:
                self.pending.pop(request_id, None)
            call.before_send = None
            _CALL.reset(token)

    @contextmanager
    def request(self, request, *, before_send):
        """Bind new extension/read RPCs across the SDK's HTTP worker boundary."""
        payload = request.model_dump(by_alias=True, mode="json", exclude_none=True)
        params = {k: v for k, v in (payload.get("params") or {}).items() if k != "_meta"}
        call = _Call(self, self.client.session, "", "", None, before_send,
                     method=payload["method"], parameters=digest(params))
        token = _CALL.set(call)
        try:
            yield
        finally:
            call.active = False
            for request_id in call.request_ids:
                self.pending.pop(request_id, None)
            call.before_send = None
            _CALL.reset(token)

    def _check(self, call):
        if call.before_send is not None:
            try:
                call.before_send()
            except (Exception, asyncio.CancelledError):
                raise HTTPApprovalRefused("The HTTP dispatch guard refused this send") from None
        if call.approval is not None:
            try:
                require_current(call.approval)
            except ValueError:
                raise HTTPApprovalRefused("The HTTP invocation owner is no longer current") from None
        if (
            not call.active
            or call.guard is not self
            or self.client._retired
            or self.client.session is not call.session
            or not self.client.is_connected
        ):
            raise HTTPApprovalRefused("The HTTP tool call is no longer active")
        approval = call.approval
        if approval is not None:
            try:
                current = self.describe()
            except ValueError as error:
                raise HTTPApprovalRefused(
                    "The HTTP authorization pipeline changed"
                ) from error
            if (
                not approval.active
                or not approval.consumed
                or approval.client is not self.client
                or approval.session is not call.session
                or approval.binding != current
            ):
                raise HTTPApprovalRefused(
                    "The approved HTTP authorization changed before send"
                )

    def queued(self, message):
        payload = message.message.model_dump(by_alias=True, mode="json", exclude_unset=True)
        if "id" not in payload:
            return  # SDK cancellation notifications are not a second invocation.
        call = _CALL.get()
        if payload.get("method") != "tools/call" and call is None:
            self.ordinary[payload["id"]] = None
            if len(self.ordinary) > 4096:
                self.ordinary.popitem(last=False)
            return
        if call is None or call.guard is not self:
            raise ValueError("HTTP tool request has no current invocation")
        self._check(call)
        params = payload.get("params", {})
        request_id = payload.get("id")
        if (
            type(request_id) not in (int, str)
            or request_id in self.pending
            or call.queued
            or payload.get("method") != call.method
            or (call.parameters is not None and digest({k: v for k, v in params.items() if k != "_meta"}) != call.parameters)
            or (call.parameters is None and (params.get("name") != call.tool
                or request_digest(params.get("arguments")) != call.arguments))
        ):
            raise ValueError("The queued HTTP tool request changed")
        expected = None
        if call.approval is not None or call.parameters is not None or call.continuation:
            # No continuation/resumption or new authority can be smuggled into
            # the exact fresh call this API exposes.
            if call.method == "tools/call" and (
                any(
                    k not in (("name", "arguments", "_meta", "inputResponses", "requestState")
                              if call.continuation else ("name", "arguments", "_meta")) and v is not None
                    for k, v in params.items()
                )
                or type(params.get("_meta", {})) is not dict
            ):
                raise ValueError("HTTP tool continuation metadata is unsupported")
            metadata = getattr(message, "metadata", None)
            extra = getattr(metadata, "headers", None) or {}
            if (
                getattr(metadata, "resumption_token", None) is not None
                or type(extra) is not dict
                or any(
                    type(k) is not str
                    or type(v) is not str
                    or not (
                        k.lower() in ("mcp-protocol-version", "mcp-name", "mcp-method")
                        or k.lower().startswith("mcp-param-")
                    )
                    for k, v in extra.items()
                )
            ):
                raise ValueError("HTTP tool request headers are unsupported")
            headers = {
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "mcp-protocol-version": self.client.protocol_version,
            }
            session_id = self._session_id()
            if session_id:
                headers["mcp-session-id"] = session_id
            headers.update({k.lower(): v for k, v in extra.items()})
            if headers["mcp-protocol-version"] != self.client.protocol_version:
                raise ValueError("The HTTP protocol changed before send")
            # This is an immutable digest of the complete expected wire request,
            # including effective cookies/headers. Never log credential values.
            expected = _wire(
                self.http.build_request(
                    "POST", self.client.url, json=payload, headers=headers
                ), authenticated=call.approval is not None
            )
        call.queued = True
        call.request_ids.add(request_id)
        self.pending[request_id] = [call, expected, False]

    def _entry(self, request, *, tagged_only=False):
        tagged = request.extensions.get(_REQUEST_APPROVAL)
        if tagged is not None:
            # HTTPX preserves extensions when constructing redirect requests,
            # including redirects that replace POST/body with GET/no body.
            if (
                type(tagged) is not list
                or len(tagged) != 3
                or not isinstance(tagged[0], _Call)
                or not any(self.pending.get(i) is tagged for i in tagged[0].request_ids)
            ):
                raise HTTPApprovalRefused(
                    "The HTTP request authority is no longer current"
                )
            self._check(tagged[0])
            return tagged
        if tagged_only:
            # Auth flows can yield unrelated form/opaque HTTP requests. They
            # have no MCP invocation tag and retain ordinary SDK behavior.
            return
        if request.method != "POST":
            return
        payload = json.loads(request.content)
        if not isinstance(payload, dict):
            return
        if "id" not in payload:
            return
        entry = self.pending.get(payload.get("id"))
        if entry is None:
            if payload.get("id") in self.ordinary:
                self.ordinary.pop(payload["id"])
                return
            raise HTTPApprovalRefused(
                "HTTP request was withdrawn or never registered"
            )
        call, _, _ = entry
        self._check(call)
        return entry

    def before_auth(self, request):
        # Refuse a substituted auth flow before it can itself do I/O. The final
        # request hook still checks the post-auth wire request, including cookies.
        entry = self._entry(request)
        if entry is not None:
            request.extensions[_REQUEST_APPROVAL] = entry
        return entry

    async def before_send(self, request):
        # HTTPX calls request hooks after auth, on each actual send. There is no
        # await between this check and returning to its transport dispatch.
        observer = getattr(self.client, "_observe_authorization", None)
        if observer is not None:
            await observer(request)
        entry = self._entry(request, tagged_only=True)
        credentials = digest([request.headers.get("authorization"), request.headers.get("cookie")])
        defaults = self.authorization_state()
        # Shared resource permission is host supplied and evaluated at the real
        # send, not cached at connection startup. All reads use this boundary.
        authorize = getattr(self.client, "_resource_dispatch", None)
        if authorize is not None and request.method == "POST":
            from mcp import types
            try:
                payload = json.loads(request.content)
            except (ValueError, UnicodeError):
                payload = None  # Auth token requests may be opaque, not MCP.
            if isinstance(payload, dict) and payload.get("method") in ("resources/read", "resources/directory/read"):
                try:
                    await authorize(types.JSONRPCRequest.model_validate(payload))
                except (Exception, asyncio.CancelledError):
                    raise HTTPApprovalRefused("Resource permission refused before dispatch") from None
                entry = self._entry(request, tagged_only=True)
                if digest([request.headers.get("authorization"), request.headers.get("cookie")]) != credentials:
                    raise HTTPApprovalRefused("Resource credentials changed during authorization")
                if self.authorization_state() != defaults:
                    raise HTTPApprovalRefused("Resource authorization defaults changed during permission check")
        if entry is None:
            return
        call, expected, sent = entry
        if call.parameters is not None:
            if sent:
                raise HTTPApprovalRefused("The explicit MCP request was already sent")
            entry[2] = True
        if expected is not None:
            if sent:
                # A redirect may carry a streaming or empty replacement body.
                # No second send is authorized, so refuse before reading it.
                raise HTTPApprovalRefused("The approved HTTP request was already sent")
            try:
                wire = _wire(request, authenticated=call.approval is not None)
            except (ValueError, UnicodeError) as error:
                raise HTTPApprovalRefused(
                    "The approved HTTP request is no longer exact"
                ) from error
            if wire != expected:
                raise HTTPApprovalRefused(
                    "The approved HTTP request changed before send"
                )
            # A redirect/auth challenge must not silently resend an approved
            # tool operation. Ordinary unscoped SDK behavior is unchanged.
            entry[2] = True


class AuthorizedHTTPClient:
    """Use the public HTTP client API; keep its TLS/proxy/auth implementation."""

    def __init__(self, client, guard):
        self.client, self.guard = client, guard

    def __getattr__(self, name):
        return getattr(self.client, name)

    async def send(self, request, **kwargs):
        # SDK redirects may wrap the already-buffered JSON body in a stream.
        # Materialize that body before the checks; no authority is consumed yet.
        request_id = None
        if (request.method == "GET" and "last-event-id" in request.headers
                and self.guard.client.protocol_version == "2026-07-28"):
            # Modern observation recovery is a fresh POST, not legacy SSE GET.
            # Refuse before network even if a server supplied an SSE event ID.
            import httpx2
            raise httpx2.TransportError("Legacy SSE resumption is unavailable on modern MCP")
        if request.method == "POST":
            await request.aread()
            payload = json.loads(request.content)
            if isinstance(payload, dict):
                request_id = payload.get("id")
        try:
            entry = self.guard.before_auth(request)
            if (
                entry is not None
                and entry[1] is not None
                and entry[0].approval is not None
                and kwargs.get("auth") is not None
            ):
                raise HTTPApprovalRefused(
                    "Per-request HTTP authentication is unsupported"
                )
            return await self.client.send(request, **kwargs)
        except HTTPApprovalRefused:
            # A local refusal belongs to this RPC, not every waiter sharing the
            # connection. It neither sends nor retries the refused request. A
            # prior sent request (e.g. a redirect response) remains historical.
            # Keep the original RPC correlation even if the refused request's
            # body was changed after construction. This ID grants no authority.
            if type(request_id) not in (int, str):
                raise
            module = type(self.client).__module__.split(".")[0]
            if module not in ("httpx", "httpx2"):
                raise
            response = importlib.import_module(module).Response
            return response(
                200,
                request=request,
                json={
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        # Do not collide with SDK CONNECTION_CLOSED (-32000):
                        # local refusal affects this invocation, not the session.
                        "code": LOCAL_APPROVAL_REFUSED,
                        "message": "HTTP approval refused before this send.",
                    },
                },
                extensions={"mcp.local_approval_refusal": True},
            )

    @asynccontextmanager
    async def stream(self, method, url, **kwargs):
        # Older supported SDKs use stream(); current SDKs call build_request +
        # send directly. Both enter the same pre-auth and final-send checks.
        send = {k: kwargs.pop(k) for k in ("auth", "follow_redirects") if k in kwargs}
        request = self.client.build_request(method, url, **kwargs)
        response = await self.send(request, stream=True, **send)
        try:
            yield response
        finally:
            await response.aclose()


class ApprovalSendStream:
    """Observe the SDK's exact RPC ID before it crosses the transport queue."""

    def __init__(self, stream, guard):
        self.stream, self.guard = stream, guard

    async def send(self, message):
        self.guard.queued(message)
        await self.stream.send(message)

    def send_nowait(self, message):
        self.guard.queued(message)
        self.stream.send_nowait(message)

    async def aclose(self):
        await self.stream.aclose()

    def close(self):
        self.stream.close()

    def clone(self):
        return type(self)(self.stream.clone(), self.guard)

    async def __aenter__(self):
        await self.stream.__aenter__()
        return self

    async def __aexit__(self, *args):
        return await self.stream.__aexit__(*args)
