"""Connection-local stateless HTTP profile and poll-only Events binding.

The SDK still owns RPC IDs, negotiation, metadata and dispatch. This profile
adds Events parameter headers at queue admission and verifies the complete
request again before authentication, at actual send, and after a bounded
response. It installs before discovery, applies to core RPCs too, and never
adds policy, automatic retry, a second HTTP client, or reusable authorization.
"""

import asyncio
import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass
from ipaddress import ip_address

from mcp import types
from pydantic import ConfigDict, TypeAdapter

from .approval_binding import digest, request_digest
from .event_protocol import EVENTS, _GuardedEvents, declares_events
from .http_approval import HTTPApprovalRefused, _wire
from .sdk_compat import (
    MCP_ERROR_CLASS,
    MCPProtocolError,
    describe_mcp_error,
    is_modern_protocol_version,
)

MAX_HTTP_BYTES = 4 * 1024 * 1024
_EVENT_CALL = ContextVar("mcp_http_events_call", default=None)
logger = logging.getLogger(__name__)


class _Params(types.RequestParams):
    model_config = ConfigDict(extra="allow")


def _helpers():
    # SDK 1.x must remain importable for ordinary clients. An opt-in profile
    # fails before negotiation when the required modern helpers are unavailable.
    try:
        from mcp.shared.inbound import (
            encode_header_value,
            find_invalid_x_mcp_header,
            mcp_param_headers,
            x_mcp_header_map,
        )
    except ImportError:
        raise ValueError("HTTP Events requires the modern SDK header helpers") from None
    return encode_header_value, find_invalid_x_mcp_header, mcp_param_headers, x_mcp_header_map


def _event_headers(name, arguments, schema):
    encode, invalid, render, mapping = _helpers()
    if invalid(schema) is not None:
        raise ValueError("Invalid Events x-mcp-header annotation")
    paths = mapping(schema)
    # The SDK codec also renders floats and arbitrary-sized integers. The
    # transport contract for annotated arguments is narrower than that helper.
    for path in paths:
        value, node = arguments, schema
        for key in path:
            node = node["properties"][key]
            value = value.get(key) if type(value) is dict else None
        if value is None:
            continue
        expected = {"string": str, "boolean": bool, "integer": int}[node["type"]]
        if type(value) is not expected or (
            type(value) is int and abs(value) > 2**53 - 1
        ):
            raise ValueError("Invalid annotated Events argument")
    return {"mcp-name": encode(name), **{k.lower(): v for k, v in render(paths, arguments).items()}}


@dataclass
class _EventCall:
    profile: object
    method: str
    params: str
    headers: dict
    task: object
    binding: object
    active: bool = True
    queued: bool = False

    def check(self):
        if not self.active or self.task.cancelling():
            raise HTTPApprovalRefused("The HTTP Events invocation is no longer active")
        try:
            self.binding.check()
        except ValueError:
            # A revoked wait expires only its own queued authority, never the
            # static profile shared with separately approved ordinary calls.
            self.active = False
            raise HTTPApprovalRefused("The HTTP Events owner is no longer current") from None


class StaticHTTPEventsProfile:
    """HTTPS or numeric loopback HTTP, static headers, no cookies/auth flows."""

    def __init__(self, client, http, guard):
        _helpers()
        self.client, self.http, self.guard = client, http, guard
        self.endpoint = client.url
        self.configuration = digest(client._approval_configuration())
        self.session = None
        self.protocol = None
        self.discovery = None
        self.active = True
        self.pending = {}
        request = http.build_request("POST", self.endpoint, json={})
        url = request.url
        try:
            secure = url.scheme == "https" or (
                url.scheme == "http" and ip_address(url.host).is_loopback
            )
        except ValueError:
            secure = False
        if (
            not secure or not url.host or url.userinfo or url.fragment
            or url != type(url)(self.endpoint)
            or any(
                key.lower() == "cookie" or key.lower().startswith(("mcp-", "last-event-id"))
                for key in http.headers
            )
        ):
            self.refuse()
        self.url = str(url)
        # Disable compression before pinning defaults, so the response cap
        # applies before any transparent decompression.
        http.headers["accept-encoding"] = "identity"
        self.defaults = _wire(http.build_request("POST", self.endpoint, json={}))
        self.check()

    def refuse(self):
        self.active = False
        raise HTTPApprovalRefused("The static HTTP Events connection is no longer current")

    def check(self):
        try:
            self._check()
        except (ValueError, TypeError, AttributeError, KeyError):
            self.refuse()

    def _check(self):
        c = self.client
        if (
            not self.active or c._retired or not c.events_enabled
            or c._shutdown_event.is_set()
            or (c._ready_event.is_set() and not c.is_connected)
            or digest(c._approval_configuration()) != self.configuration
            or c._approval_http is not self.guard
            or self.http.auth is not None
            or self.http.event_hooks["request"] != [self.guard.hook]
            or self.http.event_hooks["response"]
            or list(self.http.cookies.jar)
            or _wire(self.http.build_request("POST", self.endpoint, json={})) != self.defaults
            or (self.session is not None and c.session is not self.session)
            or self.guard._session_id() is not None
            or (self.protocol is not None and (
                c.protocol_version != self.protocol
                or self.session.protocol_version != self.protocol
                or digest(self.session.discover_result.model_dump(
                    by_alias=True, mode="json", exclude_unset=True
                )) != self.discovery
            ))
        ):
            self.refuse()

    def adopt(self):
        self.check()
        if not is_modern_protocol_version(self.session.protocol_version):
            self.refuse()
        self.protocol = self.session.protocol_version
        self.discovery = digest(self.session.discover_result.model_dump(
            by_alias=True, mode="json", exclude_unset=True
        ))
        self.check()

    def queued(self, message, payload):
        if payload.get("method") == "notifications/cancelled":
            self.pending.pop((payload.get("params") or {}).get("requestId"), None)
            return  # The modern SDK consumes this without notification POST I/O.
        self.check()
        request_id, method = payload.get("id"), payload.get("method")
        metadata = getattr(message, "metadata", None)
        extra = getattr(metadata, "headers", None)
        if type(extra) is dict and all(type(k) is str for k in extra):
            lowered = {k.lower(): v for k, v in extra.items()}
            if len(lowered) != len(extra):
                self.refuse()
            extra.clear()
            extra.update(lowered)
        params = payload.get("params") or {}
        meta = params.get("_meta") or {}
        version = meta.get("io.modelcontextprotocol/protocolVersion")
        capabilities = meta.get("io.modelcontextprotocol/clientCapabilities") or {}
        if (
            type(request_id) not in (int, str) or request_id in self.pending
            or not is_modern_protocol_version(version)
            or (self.protocol is not None and version != self.protocol)
            or method == "initialize" or type(extra) is not dict
            or extra.get("mcp-protocol-version") != version
            or extra.get("mcp-method") != method
            or getattr(metadata, "resumption_token", None) is not None
            or (capabilities.get("extensions") or {}).get(EVENTS) != {}
            or any(
                type(k) is not str or type(v) is not str
                or not (k in ("mcp-protocol-version", "mcp-method", "mcp-name")
                        or k.startswith("mcp-param-"))
                for k, v in extra.items()
            )
        ):
            self.refuse()
        owner = None
        if method.startswith("events/"):
            owner = _EVENT_CALL.get()
            if (
                owner is None or owner.profile is not self or not owner.active
                or owner.task is not asyncio.current_task()
                or owner.queued or owner.method != method
                or request_digest({k: v for k, v in params.items() if k != "_meta"}) != owner.params
            ):
                self.refuse()
            owner.check()
            owner.queued = True
            # Metadata is the SDK transport's per-RPC header envelope. Update it
            # before it crosses the task/queue boundary, never at a later hook.
            extra.update(owner.headers)
        headers = {
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
            **extra,
        }
        self.pending[request_id] = [
            _wire(self.http.build_request("POST", self.endpoint, json=payload, headers=headers)),
            False, owner,
        ]

    def _entry(self, request):
        self.check()
        if request.method != "POST" or str(request.url) != self.url:
            self.refuse()
        try:
            payload = json.loads(request.content)
            entry = self.pending.get(payload.get("id"))
        except (ValueError, TypeError, AttributeError):
            self.refuse()
        if entry is None:
            raise HTTPApprovalRefused("The static HTTP Events request is no longer active")
        owner = entry[2]
        if owner is not None:
            owner.check()
        if _wire(request) != entry[0]:
            self.refuse()
        return entry

    def before_auth(self, request):
        self._entry(request)

    def before_send(self, request):
        entry = self._entry(request)
        if entry[1]:
            self.refuse()
        entry[1] = True

    async def received(self, request, response):
        try:
            self._entry(request)
            content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
            if (
                response.is_redirect or response.status_code in (401, 403)
                or "set-cookie" in response.headers
                or "mcp-session-id" in response.headers
                or response.request is not request
                or response.headers.get("content-encoding", "identity").lower() != "identity"
                or content_type not in ("application/json", "text/event-stream")
            ):
                self.refuse()
            length = response.headers.get("content-length")
            if length is not None and (
                len(length) > 10 or not length.isascii() or not length.isdecimal()
                or int(length) > MAX_HTTP_BYTES
            ):
                self.refuse()
            body = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=64 * 1024):
                if len(body) + len(chunk) > MAX_HTTP_BYTES:
                    self.refuse()
                body.extend(chunk)
            if length is not None and int(length) != len(body):
                self.refuse()
            self._entry(request)
            buffered = type(response)(
                response.status_code, headers=response.headers, content=bytes(body),
                request=request, extensions=response.extensions,
            )
            request_id = json.loads(request.content)["id"]
            try:
                if content_type == "application/json":
                    if not self._correlate(
                        json.loads(body), request_id, allow_null_error=response.status_code >= 400
                    ):
                        self.refuse()
                else:
                    # Reuse the SDK's SSE parser rather than implement a second
                    # framing dialect. Validate before any frame enters its
                    # shared dispatcher: an ID from another POST cannot settle
                    # that other waiter.
                    from mcp.client.streamable_http import EventSource

                    complete = False
                    async for event in EventSource(buffered, max_event_size=MAX_HTTP_BYTES):
                        if event.id or event.retry is not None or complete:
                            self.refuse()  # No resumable streams or extra results.
                        if event.data:
                            complete = self._correlate(json.loads(event.data), request_id)
                    if not complete:
                        self.refuse()
                self._entry(request)
            except (ValueError, UnicodeError):
                self.refuse()
            return buffered
        finally:
            await response.aclose()

    def _correlate(self, payload, request_id, *, allow_null_error=False):
        if type(payload) is not dict or payload.get("jsonrpc") != "2.0":
            self.refuse()
        if "method" in payload:
            if "id" in payload or type(payload["method"]) is not str:
                self.refuse()
            return False  # Request-related SSE notification, not a response.
        if (
            ("result" in payload) == ("error" in payload)
            or (payload.get("id") != request_id and not (
                allow_null_error and payload.get("id") is None and "error" in payload
            ))
            or (payload.get("id") is not None and type(payload["id"]) is not type(request_id))
        ):
            self.refuse()
        return True

    def finished(self, request_id):
        self.pending.pop(request_id, None)

    def close(self):
        self.active = False
        self.pending.clear()


class BoundHTTPEvents(_GuardedEvents):
    """One exact opened connection. No reconnect, polling loop or implicit retry."""

    def __init__(self, profile):
        self.profile = profile
        self.session = profile.session
        self.check()
        if not declares_events(self.session, self.profile.protocol):
            raise ValueError("Server did not advertise the Events extension")

    def check(self):
        self._check_guard()
        self.profile.check()
        if (
            self.session is None or self.session is not self.profile.session
            or not self.profile.client.is_connected
            or self.profile.client._events_http is not self.profile
            or self.profile.protocol is None
        ):
            raise ValueError("The bound HTTP Events session is no longer current")

    def checkpoint_identity(self):
        try:
            self.check()
        except ValueError:
            return None
        return digest({
            "version": 1, "transport": "streamable-http-events",
            "configuration": self.profile.configuration,
            "endpoint": self.profile.url, "defaults": self.profile.defaults,
            "protocol": self.profile.protocol,
        })

    async def _rpc(self, method, params, headers):
        self.check()
        # Freeze the caller's tree before the first await.
        request_digest(params)
        params = json.loads(json.dumps(params, allow_nan=False))
        owner = _EventCall(
            self.profile, method, request_digest(params), headers, asyncio.current_task(), self
        )
        token = _EVENT_CALL.set(owner)
        try:
            result = await self.session.send_request(
                types.Request(method=method, params=_Params.model_validate(params)),
                TypeAdapter(dict),
            )
            self.check()
            return result
        except MCP_ERROR_CLASS as error:
            self.check()
            info = describe_mcp_error(error)
            raise MCPProtocolError(
                f"HTTP Events request failed: {info['message']}", **info
            ) from error
        except Exception:
            self._check_guard()  # SDK validation errors may also contain stale peer bytes.
            raise
        finally:
            owner.active = False
            for request_id, entry in list(self.profile.pending.items()):
                if entry[2] is owner:
                    self.profile.finished(request_id)
            _EVENT_CALL.reset(token)

    async def list_events(self, cursor=None):
        self.check()
        if cursor is not None and type(cursor) is not str:
            raise ValueError("Events list cursor must be a string or None")
        result = await self._rpc(
            "events/list", {} if cursor is None else {"cursor": cursor}, {}
        )
        _, invalid, _, _ = _helpers()
        if type(result.get("events")) is list:
            accepted = []
            for event in result["events"]:
                if type(event) is dict and invalid(event.get("inputSchema")) is not None:
                    logger.warning("Excluding HTTP event with invalid x-mcp-header annotations")
                else:
                    accepted.append(event)
            result = {**result, "events": accepted}
        self.check()
        return result

    async def poll_events(self, name, arguments, cursor, max_events, input_schema):
        self.check()
        if (
            type(name) is not str or not name or type(arguments) is not dict
            or type(input_schema) not in (dict, bool)
            or (cursor is not None and type(cursor) is not str)
            or (max_events is not None and (type(max_events) is not int or max_events < 1))
        ):
            raise ValueError("Invalid Events poll parameters")
        request_digest(arguments)
        request_digest(input_schema)
        params = {"name": name, "arguments": arguments, "cursor": cursor}
        if max_events is not None:
            params["maxEvents"] = max_events
        # send_request omits None-valued cursor; absent and null are identical
        # in Events. Bind the SDK's actual serialized params at admission.
        if cursor is None:
            params.pop("cursor")
        return await self._rpc(
            "events/poll", params, _event_headers(name, arguments, input_schema)
        )