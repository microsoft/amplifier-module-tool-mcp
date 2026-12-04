"""Observe one HTTP connection; restrict only its opt-in Skills invocations.

No probing connection, auth flow or transport policy is added. Ordinary traffic
can disqualify Skills, but is never refused by this observer.
"""

import json
from contextlib import aclosing, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from ipaddress import ip_address

from .approval_binding import digest
from .http_approval import HTTPApprovalRefused, _wire
from .sdk_compat import is_modern_protocol_version
from .skills_provider import MAX_METADATA_JSON_BYTES, result_byte_limit

_CALL = ContextVar("mcp_http_skills_call", default=None)
_TAG = "amplifier.mcp.skills_send"
_METHODS = ("skills/list", "skills/get", "resources/read")
_MAX_OUTSTANDING = 128
MAX_HTTP_JSON_BYTES = MAX_METADATA_JSON_BYTES
_VARIABLE_HEADERS = {
    "accept", "accept-encoding", "content-type", "content-length",
    "mcp-method", "mcp-name", "mcp-protocol-version",
}


@dataclass(eq=False)
class _Invocation:
    guard: object
    request_id: int | str | None = None
    wire: str | None = None
    sent: bool = False
    active: bool = True
    received: bool = False
    byte_limit: int = MAX_HTTP_JSON_BYTES


class HTTPSkillsObserver:
    @classmethod
    def attach(cls, client, http, guard):
        """Unsupported profiles must not install even a passive observer."""
        try:
            request = http.build_request("POST", client.url, json={})
            secure = request.url.scheme == "https" or (
                request.url.scheme == "http" and ip_address(request.url.host).is_loopback
            )
            configured_cookies = [
                value for key, value in client.headers.items() if key.lower() == "cookie"
            ]
            if (
                not secure or not request.url.host
                or request.url.username or request.url.password or request.url.fragment
                or request.url != type(request.url)(client.url)
                or http.auth is not None or list(http.cookies.jar)
                or http.event_hooks["request"] != [guard.hook]
                or http.event_hooks["response"]
                or any(k.lower().startswith("mcp-") for k in http.headers)
                or request.headers.get("cookie") != (
                    ", ".join(configured_cookies) if configured_cookies else None
                )
            ):
                return None
        except (ValueError, TypeError):
            return None
        return cls(client, http, guard)

    def __init__(self, client, http, guard):
        self.client, self.http, self.guard = client, http, guard
        self.active = True
        self.session = None
        self.bound = None
        self.protocol = None
        self.discovered = False
        self.pending = {}
        # A withdrawn queued read is still a Skills read, not an ordinary
        # resources/read. Keep bounded tombstones until this connection closes.
        self.withdrawn = set()
        self.hook = self.response
        self.configuration = digest(client._approval_configuration())
        request = http.build_request("POST", client.url, json={})
        self.url = str(request.url)
        self.defaults = _wire(request)
        self.principal = self._principal(request)
        # The existing approval request hook remains the sole final-send hook.
        # Response observation neither buffers nor consumes ordinary bodies.
        http.event_hooks["response"].append(self.hook)
        self.static_current()

    @staticmethod
    def _principal(request):
        return digest([
            [k.decode("latin1").lower(), v.decode("latin1")]
            for k, v in request.headers.raw
            if k.decode("latin1").lower() not in _VARIABLE_HEADERS
        ])

    def disable(self):
        self.active = False

    def static_current(self):
        try:
            valid = (
                self.active
                and self.client.offer_skills is True
                and not self.client._retired
                and not self.client._shutdown_event.is_set()
                and digest(self.client._approval_configuration()) == self.configuration
                and self.http.auth is None
                and not list(self.http.cookies.jar)
                and self.http.event_hooks["request"] == [self.guard.hook]
                and self.http.event_hooks["response"] == [self.hook]
                and _wire(self.http.build_request("POST", self.client.url, json={})) == self.defaults
            )
        except Exception:  # noqa: BLE001 -- unknown HTTP state disqualifies only Skills.
            valid = False
        if not valid:
            self.disable()
        return valid

    def adopt(self, session):
        self.session = session
        self.protocol = self.client.protocol_version
        return self.static_current() and self.discovered and is_modern_protocol_version(self.protocol)

    def current(self):
        valid = (
            self.static_current()
            and self.discovered
            and self.client.is_connected
            and self.client._approval_http is self.guard
            and self.bound is not None
            and self.client._skills is self.bound
            and self.session is not None
            and self.client.session is self.session
            and self.client.protocol_version == self.protocol
            and self.session.protocol_version == self.protocol
        )
        if not valid:
            self.disable()
        return valid

    def refuse(self):
        self.disable()
        raise HTTPApprovalRefused("The HTTP Skills invocation is no longer current")

    def _require(self, invocation):
        if (
            not invocation.active or invocation.guard is not self
            or self.bound is None or not self.bound._current()
        ):
            self.refuse()

    @contextmanager
    def call(self):
        invocation = _Invocation(self)
        self._require(invocation)
        token = _CALL.set(invocation)
        try:
            yield
            self._require(invocation)
            if not invocation.received:
                self.refuse()
        finally:
            invocation.active = False
            if invocation.request_id is not None:
                self.pending.pop(invocation.request_id, None)
                if not invocation.sent:
                    self.withdrawn.add(invocation.request_id)
            _CALL.reset(token)

    def queued(self, message, payload):
        # The SDK can emit cancellation from inside the abandoned caller's
        # context. Scope exit retires the entry without obstructing cancellation.
        if payload.get("method") == "notifications/cancelled":
            return
        invocation = _CALL.get()
        if invocation is None or invocation.guard is not self:
            return
        self._require(invocation)
        metadata = getattr(message, "metadata", None)
        extra = getattr(metadata, "headers", None) or {}
        request_id = payload.get("id")
        if (
            payload.get("method") not in _METHODS
            or type(request_id) not in (int, str)
            or invocation.request_id is not None or request_id in self.pending
            or len(self.pending) + len(self.withdrawn) >= _MAX_OUTSTANDING
            or getattr(metadata, "resumption_token", None) is not None
            or type(extra) is not dict
            or any(
                type(k) is not str or type(v) is not str
                or k.lower() not in ("mcp-protocol-version", "mcp-method", "mcp-name")
                for k, v in extra.items()
            )
        ):
            self.refuse()
        headers = {
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
            "accept-encoding": "identity",
            "mcp-protocol-version": self.protocol,
            **extra,
        }
        invocation.wire = _wire(self.http.build_request(
            "POST", self.client.url, json=payload, headers=headers,
        ))
        invocation.request_id = request_id
        invocation.byte_limit = result_byte_limit(payload["method"])
        self.pending[request_id] = invocation

    def before_auth(self, request, kwargs, request_id):
        if kwargs.get("auth") is not None:
            self.disable()
        if type(request_id) not in (int, str):
            return None
        if request_id in self.withdrawn:
            self.refuse()
        entry = self.pending.get(request_id)
        if entry is not None:
            self._require(entry)
            request.extensions[_TAG] = entry
            # Request-only override; ordinary requests and defaults are untouched.
            request.headers["accept-encoding"] = "identity"
            if _wire(request) != entry.wire:
                self.refuse()
        return entry

    def before_send(self, request):
        # Only the SDK request tagged before auth is ours. An unrelated auth
        # flow's HTTP message need not even contain JSON or a buffered body.
        entry = request.extensions.get(_TAG)
        if (
            not self.static_current()
            or str(request.url) != self.url
            or self._principal(request) != self.principal
            or request.method != "POST"
            or "mcp-session-id" in request.headers
        ):
            self.disable()
        if entry is not None:
            self._require(entry)
            if entry.sent or _wire(request) != entry.wire:
                self.refuse()
            entry.sent = True

    async def response(self, response):
        request = response.request
        entry = request.extensions.get(_TAG)
        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if (
            not self.static_current()
            or str(request.url) != self.url
            or response.status_code != 200
            or any(k in response.headers for k in (
                "set-cookie", "mcp-session-id", "www-authenticate", "proxy-authenticate",
            ))
            or content_type != "application/json"
        ):
            self.disable()
        if entry is not None:
            self._require(entry)
            if not entry.sent or _wire(request) != entry.wire:
                self.refuse()
        elif self.active and request.headers.get("mcp-method") == "server/discover":
            self.discovered = True

    async def received(self, request, response, entry):
        """Bound only Skills bytes, before the SDK can dispatch a peer-chosen ID."""
        try:
            self._require(entry)
            if not entry.sent or response.headers.get("content-encoding", "identity").lower() != "identity":
                self.refuse()
            body = bytearray()
            async with aclosing(response.aiter_bytes(chunk_size=64 * 1024)) as chunks:
                async for chunk in chunks:
                    if len(body) + len(chunk) > entry.byte_limit:
                        self.refuse()
                    body.extend(chunk)
            payload = json.loads(body)
            if (
                not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0"
                or type(payload.get("id")) is not type(entry.request_id)
                or payload["id"] != entry.request_id
            ):
                self.refuse()
        except Exception:  # noqa: BLE001 -- never expose unverified peer bytes.
            self.refuse()
        finally:
            await response.aclose()
        # Closing the original stream can await too. No further await may
        # intervene between this veto and returning bytes to the SDK.
        self._require(entry)
        entry.received = True
        return type(response)(
            response.status_code, headers=response.headers, content=bytes(body),
            request=request, extensions=response.extensions,
        )

    def close(self):
        self.disable()
        if self.bound is not None:
            self.bound._revoke()
            self.bound = None
        self.pending.clear()
        self.withdrawn.clear()
        if self.hook in self.http.event_hooks["response"]:
            self.http.event_hooks["response"].remove(self.hook)