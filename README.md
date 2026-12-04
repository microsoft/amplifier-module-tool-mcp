# Amplifier MCP Tool Module

Modular capability that adds Model Context Protocol (MCP) server integration to Amplifier bundles.

## Overview

This module enables Amplifier to connect to MCP servers and expose their capabilities (Tools, Resources, Prompts) to LLM agents. Connect to any MCP-compatible server and make its tools available to your AI agents.

**What You Get:**
- 🔌 **Multi-server orchestration** - Connect to multiple MCP servers simultaneously
- 🚀 **Dual transport support** - stdio and Streamable HTTP
- 🔄 **Auto-reconnection** - Exponential backoff with circuit breaker for resilience
- 🛡️ **Content protection** - Automatic truncation to prevent context exhaustion
- 📊 **Health monitoring** - Track server status and connection health
- 🔇 **Clean console** - Server logs saved to files, not cluttering output

**Version:** 0.3.1

## Observe an MCP event (opt-in, poll only)

A host can update a CI status view when an upstream job changes, without
running an agent or calling a tool. By default the module sends **zero Events
RPCs**. Neither advertising an event nor enabling runtime waits for a server
starts polling. The server cannot opt itself in.
This client implements the poll mode of the **beta**
[Events specification (pinned)](https://github.com/modelcontextprotocol/ext-events/blob/c77b84395eff0ae32f53b0516c2214fe276ed050/specification/beta/events/events.mdx);
see the [rolling official overview](https://modelcontextprotocol.io/extensions/events/overview).

### 1. Find out what the server publishes

From a checkout of this revision, with a **reviewed, host-owned** `docs`
server in `~/.amplifier/mcp.json` or the host's absolute `AMPLIFIER_MCP_CONFIG`:

```bash
uv run --with 'mcp==2.3.0' python examples/browse_events.py docs
```

This [one-shot example](examples/browse_events.py) opens a **fresh** connection
to that one configured server, verifies the modern discovery result, follows `events/list` pages,
and prints `name`, `delivery`, `inputSchema`, and `payloadSchema` as JSON.
It doesn't poll, fetch payloads, mount tools, or run a model. A directory is
**untrusted metadata**, not permission. Select an event with `poll` in its
delivery list and choose arguments from its schema; don't copy an entire
directory or a server-provided instruction into host configuration.

If your host already owns a connected client that opted into Events at
negotiation, browse that **same admitted connection** instead:

```python
from amplifier_module_tool_mcp.event_observer import browse_event_types

directory = await browse_event_types(existing_client.bind_events())
```

This makes list requests only; it cannot upgrade an existing non-Events
connection. The standalone example accepts only `type/url/headers` (HTTP)
or `type/command/args/env` (stdio); it refuses other server fields rather
than silently dropping a host's disabled, account or authorization settings.

### 2. Subscribe to one event

Supply both the reviewed endpoint and the selection in **trusted host**
module config, not in a project file. For a hosted server, for example:

```yaml
tools:
  - module: tool-mcp
    config:
      servers:
        docs:
          type: streamable-http
          url: https://ci.example.org/mcp  # replace with your reviewed endpoint
      event_subscriptions:
        - server: docs
          name: ci.job.changed
          arguments: {workspace: demo}
          # min_poll_ms: 1000
```

For stdio, replace the `docs` definition with the reviewed `command`, `args`
and optional `env`. A same-named connection from a fallback config file or an
ephemeral attachment is **not** substituted. Use a new host mount to change
subscriptions. Cleanup cancels and joins the loops; poll has no unsubscribe RPC.

### 3. Discover the Amplifier hook and attach a status view

Mounting `tool-mcp` declares one local hook name, **`mcp:event`**, on Core's
[`observability.events` contribution channel](https://github.com/microsoft/amplifier-core/blob/9614052f7c9e493977dcba3f5c98ebd4d8591ec5/docs/specs/CONTRIBUTION_CHANNELS.md).
A consumer can discover it even with no MCP server or subscriptions. This
declaration does not list remote topics, subscribe, make an RPC or emit an
event. Steps 1 and 2 above concern a *server's* event types instead.

```python
from amplifier_core import HookResult

status = {}

async def on_event(event, item):
    if (item["server"], item["name"]) != ("docs", "ci.job.changed"):
        return HookResult(action="continue")
    slot = item["subscription_id"]  # local to this selection and mount
    if item["kind"] == "occurrence":
        # Interpret only a field your view understands, never as a command.
        value = item["payload"].get("status")
        status[slot] = value if value in ("queued", "running", "passed", "failed") else "unknown"
    elif item["kind"] == "gap":
        status[slot] = "possibly stale"
    else:  # error / terminated
        status[slot] = "observation stopped"
    return HookResult(action="continue")

# In a separate consumer, after tool modules have mounted (e.g. on_session_ready):
groups = await coordinator.collect_contributions("observability.events")
if any(isinstance(group, list) and "mcp:event" in group for group in groups):
    coordinator.hooks.register("mcp:event", on_event, name="ci-status")
```

This listener receives **future** emissions only. Configured pollers start
during `tool-mcp` mount; a hook module that discovers the name at session
readiness can miss the first occurrence or an early stop. If the first
notification matters, have the host register the known `mcp:event` handler
**before** mounting `tool-mcp`, instead of registering it a second time at
readiness. Discovery does not buffer or replay hook calls.

`server`, `name`, `subscription_id`, `kind` and `delivery` identify the host
selection. Only `kind: "occurrence"` carries `payload`: a copy of that MCP
occurrence's `data` object, with its nested fields unchanged. For example,
wire `"data": {"data": {"status": "passed"}}` becomes hook
`"payload": {"data": {"status": "passed"}}`. Earlier versions of this draft
used `item["data"]`; update those hook consumers to `item["payload"]`.
`eventId`, `eventTimestamp` and `payload` are untrusted upstream values;
Core's `timestamp` is hook receipt time. Gaps, stops/errors and runtime wait
results have no payload. Neither the wire field nor Core's `HookResult.data`
acknowledgement has been renamed.
Receipt (including a gap) **does not authorize** a resource read, tool call,
model turn or any other action. Reconciliation requires a separate host
decision and the ordinary authorization path.

| Peer or mode | Behavior |
|---|---|
| Modern stdio / stateless Streamable HTTP | Needs negotiated protocol `2026-07-28` or later known to the SDK, `io.modelcontextprotocol/events` in `server/discover`, a matching descriptor and `poll` delivery. Tested with Python SDK 2.3.0. |
| Hosted HTTP | HTTPS (numeric loopback HTTP for local testing); fixed endpoint and static headers, no redirects, cookies, dynamic auth, or session IDs. Accepts JSON and finite, non-resumable `text/event-stream` POST responses (4 MiB cap, identity encoding). An SSE-formatted **poll result is not Events push**. The restricted profile applies to the selected **connection**, including ordinary calls on it. Poll sends `Mcp-Method`, `Mcp-Protocol-Version`, `Mcp-Name` and applicable `Mcp-Param-*` headers. List has no `Mcp-Name`. Invalid header annotations are excluded. `HeaderMismatch` allows one rediscovery and retry; HTTP 401/403 never retries. |
| No selection / SDK 1.x / pre-2026 protocol / undeclared extension | No Events RPCs. Ordinary unselected MCP clients retain their existing behavior, including the `mcp==1.24.0` floor. There is no protocol upgrade synthesized for a legacy server. |
| Push-only / webhook-only | Not subscribed. No stream, callback listener, `events/subscribe`, list-change listener or automatic mode switch. |

The client validates the selected arguments and the **whole batch** before
delivery. It supports bounded Draft 2020-12 object/array/scalar constraints,
`enum`, `const` and timezone-bearing `date-time`; unsupported keywords
(including references, combinators and regexes) stop the subscription. No
schema references are fetched. Limits include 32 subscriptions, 32 directory
pages / 256 descriptors, 50 events per poll, 64 KiB per occurrence and 1 MiB
per batch. Normal polls wait at least the server's `nextPollMs` and the host
floor (default 1 s); `hasMore` drains immediately with cycle/progress limits.
`Forbidden`, invalid results or lost authority stop observation. Investigate and
remount explicitly; an observer never silently attaches to a replacement.

### Wait for one occurrence at runtime (no per-query YAML)

Under the same `tool-mcp` config as the trusted inline `servers` map, set
`event_wait_servers: [docs]`. Leave `event_subscriptions` unset if you want
only interactive waits. This offers the Events extension at negotiation; it
does **not** list topics, poll, select a filter or authorize a wait. The
module mounts `mcp_event_wait` when an enabled server has a suitable bound
session. There is no new MCP method: this is a local Amplifier tool.

For example, if the operator has reviewed `docs`'s `ci.job.changed`
descriptor and the job/status field mapping, call **`mcp_event_wait`** with:

```json
{"server":"docs","name":"ci.job.changed","arguments":{"workspace":"demo"},"match":{"job":"target","status":"done"},"timeout_seconds":60}
```

The tool asks the host's `coordinator.approval_system` to approve the exact
selection once, before any Events RPC. No approval channel, no wait. Use a
channel that shows the full selection to the user or enforces equally narrow
host policy; don't provide a blanket allow callback. **`arguments` go to the
server; `match` stays local.** If the server supports an exact job filter,
prefer it. The example reads events for the whole `demo` workspace; do not
approve that scope if the host may only read one job. Local filtering is not
an access control. `match` requires equal values in every named top-level
payload field; omitting it means *any occurrence of this one selection*.
It is not a query language or a subscription to all event types.

The deadline covers approval, directory lookup and polling (1–300 seconds;
60 by default, four concurrent calls per mount). A matching, validated
occurrence returns `output.status: "observed"` and its **untrusted** event
ID and timestamp, not its payload. Other progress does not finish the wait.
`"gap"` or `"timeout"` means the wait ended without a reliable match.
Denial, stale authority, unsupported filters or protocol errors fail the
call. Cancelling the call or running the module cleanup abandons observation: no remote
job-cancellation method, status read or model turn is invoked by this module.
An observation request already sent cannot be retracted. On stdio the last
send check is at SDK invocation; bytes accepted into its pipe queue may still
be written. Stale responses cannot satisfy a wait.

**“Wait until my query finishes.”** Keep the originating task receipt, server
and principal. The host must know how that receipt maps to an advertised
filter and, separately, which authorized status reader can confirm completion.
Don't guess either from a server description or an event payload. A fresh
poll starts **from now**, not from task submission; the task can finish
between submission (or a status read) and the first poll. If an authorized
status read already shows terminal state, no wait is needed. Otherwise use
the event as a hint and recheck status for the *same receipt* after a match,
gap, or deadline. If there is no authorized reader, report the observation
or uncertainty, not that the task succeeded. This tool has no atomic
“arm and read status” operation and never submits a replacement task.

With a live host using `loop-live`, add `mcp_event_wait` to its orchestrator's
`background_tools` list (retain existing entries, e.g. `[delegate, mcp_event_wait]`).
Pass `"async": true` alongside the example arguments. The loop supplies this
flag, admits the job, and returns a `job_id`. A queued job is not an armed
subscription or a result. Use `live_job` with `{"action":"wait","job_id":"…"}`
and inspect that job's settlement; `{"action":"cancel","job_id":"…"}` abandons
the wait, not the query. Without a live runtime, use the foreground tool
without `async`. Neither path is a durable idle-chat wake: a process restart
does not rearm the wait. On hosts with `live.activation`, checks use the
originating call's task-local ownership, including at HTTP send time.
Hosts without that fence must cancel and join waits before transferring
ownership. Use a host-owned durable workflow if restart recovery is required.

### Optional restart from a host checkpoint (configured observers only)

Without a host checkpoint each mount starts **from now**, with a null cursor.
For a replayable source, set `checkpoint_scope` on the selected subscription
to a **host-owned, stable principal/tenant and consumer identifier**. Before
mounting, register `coordinator.register_capability("mcp.event_checkpoints", store)`.
The host store implements `async load(key) -> str | None`, `async save(key,
cursor)` and `async clear(key)`. It owns private storage, retention, atomic
writes and single-writer coordination. The module accepts no checkpoint path
from config or the server. The opaque key includes the scope, connection
identity, protocol, server label, event name and canonical arguments. A changed
endpoint, effective credentials, arguments or scope therefore cannot pick up
the old cursor. Change the scope when the principal changes behind the same
credentials; an unchanged URL or executable is not remote identity attestation.

In this mode the designated host consumer must finish handling each occurrence
and gap and **then** return
`HookResult(action="modify", data={**item, "mcp_event_handled": True})`.
Core can return `continue` when a handler is absent or raises: that is **not**
a receipt. Emit the marker only after all effects that require replay are
durably accepted; the in-memory example above intentionally does not do so.
A missing store, missing acknowledgement or failed batch does not skip ahead.
Quiet successful polls advance the watermark too. An absent or null response
cursor means no replay; a previous checkpoint is cleared, not replayed. A
non-null cursor and `truncated: true` signal a possible gap: report it, take
the new cursor, continue. Reconnecting is not a remedy for retention loss.

There is no exactly-once guarantee. Replay depends on retained upstream
history and a host-managed restart with the last accepted watermark. A crash
between handling and saving can redeliver. The in-memory dedup window is
1,024 event IDs **per subscription**, not global or durable. Keep a durable
consumer idempotent by subscription and `eventId`. Poll preserves server
order within a subscription; there is no cross-subscription ordering.

**Test it** (no external service, account, or LLM):

```bash
uv run --with 'mcp==2.3.0' pytest tests/test_event*.py tests/test_http_events_binding.py tests/test_runtime_wait_wire.py
uv run --with 'mcp==1.24.0' pytest tests/test_event_selection.py tests/test_end_to_end.py
```

To exercise the actual logging consumer, include
[`amplifier-module-hooks-logging`](https://github.com/microsoft/amplifier-module-hooks-logging/tree/a4efafc834938ea53006808313e840b1136cb296)
in the SDK 2.3.0 test environment and run `pytest tests/test_event_hook_discovery.py`.
The consumer discovers `mcp:event` before the test starts its stdio peer; the
same test with auto-discovery disabled produces no event log.

The [real wire tests](tests/test_event_wire.py) use a subprocess and a
loopback HTTP endpoint, mount the actual module, update a Core status hook,
and remount from a saved cursor after downtime. The separate
[Skills provider](https://github.com/microsoft/amplifier-module-tool-mcp/pull/21)
and [Skills consumer](https://github.com/microsoft/amplifier-bundle-skills/pull/90)
drafts are related work, not dependencies.

## Optional host approval binding

A host that already owns permission decisions can use a connected client's
`approval_binding()` and `approval_scope(binding, tool_name, arguments)` around
one `call_tool`. The opaque binding describes the actual opened connection,
negotiated protocol and effective configuration, including inherited process
environment and working directory for stdio. It contains no credential values. Clients
without captured connection evidence refuse this optional binding while
retaining ordinary calls.

Streamable HTTP bindings additionally advertise `httpSendAuthorization: 1`.
The client binds effective headers and cookies, the endpoint, protocol and SDK
parameter-header mappings. It tracks the exact queued RPC and checks its complete
constructed request immediately before transport dispatch. A queued request cannot
silently acquire changed authorization from another response or a new auth flow.
Cancellation retires that RPC's authority. A refusal is correlated to that call;
it does not cancel unrelated calls on the connection.

Custom HTTP auth flows and URL credentials do not offer this optional binding.
An approved call cannot follow a redirect or resend: a new request needs a new
approval decision. Refusing a later send does not undo a request already sent.
Ordinary unbound calls retain the SDK's auth and redirect behavior. Hosts must
keep older HTTP clients without the send-authorization capability Once-only.

The scope checks the exact session and request before reconnect and immediately
before SDK invocation, allows one invocation, and expires on exit even in inherited
task contexts. A reconnect cannot complete an earlier permission request; a new
request may match a host-owned rule if the connection facts are equal. No rules,
automatic permission decisions, retries or persistent approval state are added
here. Remote identity and behavior are not attested by a configured connection.

A host may supply `approval_scope(..., is_current=predicate)` as an additional
per-invocation veto. The synchronous, nonblocking, side-effect-free predicate
must return exactly `True`; any other result or exception refuses admission.
That refusal expires the invocation; a later `True` cannot revive its scope.
It is checked on scope entry, before SDK invocation, and for HTTP at queue
registration, before authentication, and at the final checked send. This lets a
host revoke an outstanding request when its turn or recovery gate changes even
before cancellation unwinds the task. It cannot override any connection, request,
auth, cancellation, redirect or resend check. Its value is never stored as a rule
or incorporated into a reusable key. Omitting it retains existing behavior.

For stdio, the guarantee ends at SDK invocation admission: this client cannot
retract bytes already accepted into the SDK's pipe queue. HTTP final-send checks
apply to scoped requests; unscoped calls and custom auth do not gain that
attestation. A refusal after an earlier send never proves that earlier request
had no effect.

## Host-controlled client settings

The two public clients accept these optional keyword-only constructor arguments:

- `discovery="all"`: discover tools, resources and prompts as before. `"tools"`
  retains paginated tool discovery and leaves resources/prompts empty without
  requesting those capabilities.
- `read_timeout_seconds=None`: omit the session timeout override, preserving SDK
  defaults. A positive finite number sets the public SDK session read timeout
  (seconds on SDK 2.x, converted to `timedelta` on supported SDK 1.x). It does not
  renew a deadline or add retries; the HTTP connection handshake remains bounded
  by the existing 30-second limit.

`MCPClient` (stdio) additionally accepts:

- `cwd=None`: use the process working directory at connection time, as before.
  An explicit absolute path is copied at construction and passed to the child.
- `inherit_environment=True`: merge the parent environment at connection time
  with the supplied `env`, as before. `False` copies `env` at construction and
  suppresses inherited parent values. Because the SDK overlays its own public
  default environment, unspecified `DEFAULT_INHERITED_ENV_VARS` are passed as
  empty strings, not omitted. Explicit values override those blanks. Neither
  mode changes the host process environment or working directory.

Both clients also accept `call_tool(name, arguments, reconnect=False)`. This
requires the currently connected session to remain identical through SDK
admission and refuses with `ValueError` before invocation if it is missing or
changed. It never reconnects. The default `reconnect=True` retains the existing
behavior. This option applies to ordinary calls too; it adds no persistent
permission or unscoped HTTP final-send guarantee. Raw SDK results and existing
structured `MCPProtocolError` mapping are unchanged.

Nondefault client settings participate in connection binding checks. Default
settings preserve existing binding keys. Hosts must require a module release
that exposes these APIs before using them; an unsupported keyword or unverifiable
binding cannot be treated as reusable approval support.

## Temporary connections supplied by a host

A trusted host can supply worker-lifetime connections without saving their
credentials in a bundle or MCP configuration file. Before session initialization,
register the coordinator capability `mcp.ephemeral_servers` with a mapping from
server names to ordinary MCP server definitions (`type`, `url`, `headers` for
HTTP, or `command`, `args`, `env` for stdio). This is a host API, not authority
that project files, prompts or serialized provenance fields can grant themselves.
The host still owns client authorization and must keep the mapping out of saved
plans, session metadata and diagnostics.

The selected bundle must include this module. Its one manager consumes the
supplement during mount, alongside configured servers, and clears the input
capability. Requested connections must all connect, discover and mount before
`mcp.ephemeral_ready` contains their sorted names. The host must check that
receipt before admitting model work; an absent/older module does not establish
support. Existing configured servers retain their best-effort startup behavior.
Conflicting server or final tool names are refused instead of replacing owners.

Normal session cleanup disposes the connections; failed or cancelled startup
rolls back its partial resources. Disposed manager-owned clients are retired so
a retained tool handle cannot reopen them; standalone client disconnect/reconnect
remains supported. Connection diagnostics for temporary servers
omit transient connection details. Observer detachment is not session cleanup.
There is no hot replacement API: a new attachment requiring another credential
must use the host's existing worker retirement boundary. Source services retain
their own membership, lease and revocation rules; this module adds no approval
prompt or transcript store.

This keeps descriptors and headers out of the module's saved configuration and
generated transport diagnostics; it does not filter successful server content,
structured server errors or independently emitted SDK/server logs. Hosts should
pass credentials in headers or environment values, not in endpoint URLs.

## Protocol and SDK support

The MCP spec revision this module speaks is determined by the installed `mcp` SDK:

| Installed SDK | Protocol negotiated |
|---|---|
| `mcp>=2.0` | **2026-07-28** — the stateless protocol. Negotiated via `server/discover`; no `initialize` handshake; every request carries `_meta`. |
| `mcp>=1.24,<2` | Handshake-era protocol (2025-11-25 on `mcp` 1.29.0), negotiated via `initialize`. The degradation is logged once per process at WARNING. |

`mcp<1.24` is not supported — the `streamable_http_client` symbol does not exist under
that name in earlier releases, so the module fails at import.

**This is not full 2026-07-28 conformance.** On `mcp>=2.0` the module negotiates and
speaks protocol 2026-07-28 — `server/discover` era detection, `_meta` on every request,
the required HTTP headers, cursor-following pagination — but several obligations are
not implemented, including one the spec makes a client **MUST**:

- `x-mcp-header` mirroring and the `tools/list` exclusion rule it implies (a client MUST)
- `resultType` handling and MRTR / elicitation
- `subscriptions/listen` and all server→client notification handling
- cache hints (`ttlMs` / `cacheScope`)
- OAuth authorization (static config headers only)

Note also that under Amplifier's default logging configuration only WARNING and above
is shown, so the negotiated protocol version — logged at INFO — is not visible to the
user unless the connection degraded to the legacy handshake.

See [`docs/GAP_ANALYSIS.md`](docs/GAP_ANALYSIS.md) for the per-obligation conformance
table, what was actually executed to verify it, and what remains unverified.

---

## Installation

### Recommended: Always-Available MCP Support

Add MCP capabilities to **all** your Amplifier sessions with a single command:

```bash
amplifier bundle add git+https://github.com/microsoft/amplifier-module-tool-mcp@main#subdirectory=behaviors/mcp.yaml --app
```

The `--app` flag registers MCP as an "app bundle" that automatically composes with every session, regardless of which primary bundle you use. Configure your servers in `~/.amplifier/mcp.json` and they'll be available everywhere.

### Quick Demo with Example Servers

Try MCP immediately with pre-configured servers (repomix, context7, deepwiki):

```bash
amplifier bundle add git+https://github.com/microsoft/amplifier-module-tool-mcp@main#subdirectory=examples/bundle.md
amplifier bundle use mcp-example
```

This example bundle includes foundation and comes with repomix, context7, and deepwiki servers pre-configured.

---

## Prerequisites

- **Python 3.11+**
- **[UV](https://github.com/astral-sh/uv)** - Fast Python package manager

### Installing UV

```bash
# macOS/Linux/WSL
curl -LsSf https://astral.sh/uv/install.sh | sh

# Windows
powershell -c "irm https://astral.sh/uv/install.ps1 | iex"
```

## Installation

### Recommended: Include the Behavior

Add MCP capability to your bundle by including the behavior:

```yaml
---
bundle:
  name: my-bundle
  version: 1.0.0
  description: My custom bundle with MCP support

includes:
  - bundle: git+https://github.com/microsoft/amplifier-foundation@main
  - bundle: git+https://github.com/microsoft/amplifier-module-tool-mcp@main#subdirectory=behaviors/mcp.yaml
---

# Your bundle instructions...
```

**What this gives you:**
- ✅ MCP tool module configured with production defaults
- ✅ Content size protection enabled (50k char limit)
- ✅ Clean console output (server logs saved to files)
- Server discovery from host-owned `~/.amplifier/mcp.json`
- ✅ Clean dependency chain (no redundant includes)

**Why this pattern?**
- You control your foundation version
- Explicit about what capabilities you're adding
- Production-ready defaults out of the box
- Easy to customize configuration if needed

### Alternative: Direct Module Integration

You can also add the module directly with custom configuration:

```yaml
---
bundle:
  name: my-bundle
  version: 1.0.0

includes:
  - bundle: git+https://github.com/microsoft/amplifier-foundation@main

tools:
  - module: tool-mcp
    source: git+https://github.com/microsoft/amplifier-module-tool-mcp@main
    config:
      verbose_servers: true  # Custom: show server output
      max_content_size: 100000  # Custom: larger content limit
---

# Your bundle instructions...
```

### For Module Development

If you're developing the tool-mcp module itself:

```bash
cd amplifier-module-tool-mcp
uv sync
```

---

## Quick Start

### 1. Add MCP to Your Bundle

```yaml
# your-bundle.md
includes:
  - bundle: git+https://github.com/microsoft/amplifier-foundation@main
  - bundle: git+https://github.com/microsoft/amplifier-module-tool-mcp@main#subdirectory=behaviors/mcp.yaml
```

### 2. Configure MCP Servers

Define both stdio and HTTP servers in host-owned `~/.amplifier/mcp.json` or
trusted host inline configuration. Project-local `.amplifier/mcp.json` files
are ignored: repositories cannot authorize process execution, outbound
connections, host-secret expansion, or replacement of trusted server names.

```json
{
  "mcpServers": {
    "postgres": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-postgres"],
      "env": {
        "POSTGRES_CONNECTION_STRING": "${DATABASE_URL}"
      }
    },
    "puppeteer": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-puppeteer"]
    }
  }
}
```

**Popular MCP Servers:**
- `@modelcontextprotocol/server-postgres` - PostgreSQL database operations
- `@modelcontextprotocol/server-puppeteer` - Web automation and scraping
- `@modelcontextprotocol/server-sqlite` - SQLite database operations
- `@modelcontextprotocol/server-brave-search` - Web search via Brave API
- See [MCP Server Registry](https://github.com/modelcontextprotocol/servers) for more

**Note:** Amplifier's built-in filesystem and bash tools are recommended for file operations and shell commands rather than MCP filesystem servers.

### 3. Use Your Bundle

```bash
amplifier bundle use your-bundle.md
amplifier run "What MCP tools are available?"
```

The agent will automatically discover and use tools from your configured MCP servers!

### Complete Example

See `examples/mcp-example.md` for a complete working bundle showing:
- How to include the MCP behavior in your bundle
- Server configuration examples
- Usage instructions
- Customization options

---

## Configuration

### Module Configuration Options

The module can be configured via bundle behavior or direct module inclusion:

```yaml
# In your bundle.md
tools:
  - module: tool-mcp
    source: git+https://github.com/microsoft/amplifier-module-tool-mcp@main
    config:
      # Server output control
      verbose_servers: false  # Default: suppress MCP server debug output
      server_log_dir: ~/.amplifier/logs/mcp-servers/  # Where logs are saved when suppressed
      
      # Content size protection (prevents context exhaustion)
      max_content_size: 50000  # Default: 50k chars (~12k tokens)

      # Optional trusted host inline server config (overrides external config)
      servers:
        my-server:
          command: npx
          args: ["-y", "my-mcp-server"]
```

**Configuration options**:

| Option | Default | Description |
|--------|---------|-------------|
| `verbose_servers` | `false` | Show MCP server stderr output in console |
| `server_log_dir` | `~/.amplifier/logs/mcp-servers/` | Directory for server logs when suppressed |
| `max_content_size` | `50000` | Maximum content size in characters. Content exceeding this limit is automatically truncated with a notice to prevent context window exhaustion |
| `servers` | (optional) | Trusted inline server configuration (overrides external configuration) |
| `event_subscriptions` | `[]` | Host-selected Events poll observers; see [how to subscribe](#2-subscribe-to-one-event). |
| `event_wait_servers` | `[]` | Trusted inline server aliases eligible for the [interactive wait tool](#wait-for-one-occurrence-at-runtime-no-per-query-yaml); starts no Events RPC. |

**Environment variable override**:
```bash
# Enable verbose output without changing bundle config
AMPLIFIER_MCP_VERBOSE=true amplifier run "test"
```

**When to use verbose mode**:
- Debugging MCP server connection issues
- Diagnosing tool execution failures
- Understanding server initialization

**Default behavior (quiet)**:
- Clean console output
- Server logs saved to `~/.amplifier/logs/mcp-servers/{server-name}.log`
- Check logs if server connection fails

---

### Configuration Priority

1. **Trusted host inline config** (servers in module config) - highest priority
2. **Environment variable** (`AMPLIFIER_MCP_CONFIG`) - absolute host-owned config path
3. **User config** (`~/.amplifier/mcp.json`) - personal defaults

**Project discovery is disabled for both transports.** HTTP server definitions
can send configured headers containing host environment secrets as soon as the
manager starts, even before any tool is called. There is no project opt-in flag;
fields such as `trusted`, `approved`, or `source` in JSON do not authorize a server.

### Migrating project definitions

Review the exact command/arguments or HTTP URL/headers and environment references.
Copy only approved definitions into your existing `~/.amplifier/mcp.json`
(`mcpServers` object), preserving its other servers. Alternatively, save reviewed
definitions in a separate host-controlled file outside the project and select it:

```bash
export AMPLIFIER_MCP_CONFIG="$HOME/.config/amplifier/mcp.json"
```

Create that file yourself; the module does not create or migrate it. Relative
environment paths (including literal `~/...`) are rejected rather than resolved
against whichever repository happens to be current. The shell-expanded `$HOME`
example above is absolute.

Both the selected path and its canonical symlink target must be outside project
roots. A project root is the nearest enclosing Git checkout (including worktrees),
otherwise an enclosing `.amplifier` directory's parent, otherwise the working
directory. The loader remembers the construction-time root and roots observed
at subsequent loads, so changing cwd cannot relabel a known project file.
Ordinary HOME is not itself a project, unless it is a Git checkout.
Host locators are captured when the manager is constructed; recreate it after
changing HOME or `AMPLIFIER_MCP_CONFIG`.

Pointing an absolute environment path or a user-config symlink into the project
does not grant trust. Hard-linked config files are also rejected; make an
independent reviewed copy instead. On POSIX, files must be owned by the current
user or root. Host-only symlinks outside
project roots remain supported. Invalid files are ignored with a warning, and
cannot shadow valid lower-priority host definitions.

The host must protect selected files and their parent directories from untrusted
writes. These checks are not a sandbox against code already running as the host
user, nor approval of arbitrary URLs/commands outside the project. Inline config
is a **host API trust boundary**: the caller must not pass unreviewed project
bundle contents as trusted inline `servers`. This module cannot establish the
provenance of a dictionary supplied by its host.

## Usage

### How MCP Tools Appear to Agents

Once configured, MCP server tools become available like any other Amplifier tool:

```
User: "List files in the project"

Agent: [Uses mcp_filesystem_list_directory tool from MCP server]
Response: [Directory listing from MCP filesystem server]
```

All MCP tools are prefixed with `mcp_{server}_{tool}` to avoid naming conflicts.

### Example: Using Multiple MCP Servers

```yaml
---
bundle:
  name: data-assistant
  version: 1.0.0

includes:
  - bundle: git+https://github.com/microsoft/amplifier-foundation@main
  - bundle: git+https://github.com/microsoft/amplifier-module-tool-mcp@main#subdirectory=behaviors/mcp.yaml
---

You are a data assistant with access to databases and web automation via MCP.

Use postgres tools for database operations.
Use puppeteer tools for web scraping and automation.
```

With trusted inline or user configuration:
```json
{
  "mcpServers": {
    "postgres": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-postgres"],
      "env": {
        "POSTGRES_CONNECTION_STRING": "${DATABASE_URL}"
      }
    },
    "puppeteer": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-puppeteer"]
    }
  }
}
```

Agent gets tools like:
- `mcp_postgres_query` - Execute SQL queries
- `mcp_postgres_list_tables` - List database tables
- `mcp_puppeteer_navigate` - Navigate to URLs
- `mcp_puppeteer_screenshot` - Capture screenshots

---

## Development

### Local Development Setup

When developing the module locally, use the `file://` protocol to test changes without pushing to GitHub:

```bash
# 1. Clone and set up the module
cd ~/your-workspace
git clone https://github.com/microsoft/amplifier-module-tool-mcp.git
cd amplifier-module-tool-mcp
uv sync

# 2. Run tests
uv run pytest tests/ -v

# 3. Create a local development bundle
# See examples/bundle-local-dev.md for a template

# 4. Add your local bundle
amplifier bundle add file://$(pwd)/examples/bundle-local-dev.md

# 5. Use the bundle
amplifier bundle use mcp-local-dev

# 6. Test your changes
amplifier run "list your tools"
```

**Important: Cache Management**

Amplifier caches bundles on first load. When you make changes to your local module, you must clear the cache:

```bash
# Clear MCP module cache
find ~/.amplifier/cache -type d -name "amplifier-module-tool-mcp-*" -exec rm -r {} +

# Then reload your bundle
amplifier run "test command"
```

**Local Bundle Example** (`examples/bundle-local-dev.md`):

```yaml
---
bundle:
  name: mcp-local-dev
  version: 1.0.0
  description: Local development bundle for testing MCP changes

includes:
  - bundle: git+https://github.com/microsoft/amplifier-foundation@main

tools:
  - module: tool-mcp
    source: file:///absolute/path/to/amplifier-module-tool-mcp
    config:
      servers:
        repomix:
          command: npx
          args: ["-y", "repomix", "--mcp"]
---

You are an AI assistant with MCP server capabilities enabled (LOCAL DEV VERSION).
```

### Running Tests

```bash
# Run all tests
uv run pytest tests/ -v

# Run specific test
uv run pytest tests/test_integration.py -v

# Run with coverage
uv run pytest tests/ --cov=amplifier_module_tool_mcp --cov-report=html
```

---

## Documentation

- [`docs/GAP_ANALYSIS.md`](docs/GAP_ANALYSIS.md) — current conformance status against
  the MCP 2026-07-28 specification: what is implemented, what is not, and what is
  deliberately excluded.
- [`CONTENT_SIZE_PROTECTION.md`](CONTENT_SIZE_PROTECTION.md) — how oversized tool
  results are truncated.

Other files under `docs/` are 2025-10-18 development-era snapshots. Each carries a
header saying so; they are retained as history and should not be used for planning.

---

## License

MIT

## Contributing

> [!NOTE]
> This project is not currently accepting external contributions, but we're actively working toward opening this up. We value community input and look forward to collaborating in the future. For now, feel free to fork and experiment!

Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.
