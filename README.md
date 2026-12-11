# Amplifier MCP Tool Module

Modular capability that adds Model Context Protocol (MCP) server integration to Amplifier bundles.

## Overview

This module connects Amplifier to MCP servers and exposes tools, resources and
prompts, with explicit host APIs for supported modern interactions and extensions.
Features are negotiated individually; this is not a universal MCP conformance claim.

**What You Get:**
- 🔌 **Multi-server orchestration** - Connect to multiple MCP servers simultaneously
- 🚀 **Dual transport support** - stdio and Streamable HTTP
- **Explicit recovery** - Failed application calls are never automatically replayed
- **Content protection** - Aggregate result bounds cover text, structured data and media
- 📊 **Health monitoring** - Track server status and connection health
- **Private diagnostics** - Child stderr is suppressed; SDK diagnostics are redacted

**Version:** 0.3.1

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
Ordinary unbound compatibility calls retain the SDK's auth and redirect behavior.
New explicit interactive and extension requests are single-send even without an
optional approval scope; authentication or redirection cannot replay them. Hosts must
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
- `read_timeout_seconds=None`: use the adapter's 60-second invocation timeout.
  A positive finite number sets that invocation deadline. A timeout never renews
  a deadline or replays a call; the connection handshake is bounded by 30 seconds.

`MCPClient` (stdio) additionally accepts:

- `cwd=None`: use the process working directory at connection time, as before.
  An explicit absolute path is copied at construction and passed to the child.
- `inherit_environment=True`: merge the parent environment at connection time
  with the supplied `env`, as before. `False` copies `env` at construction and
  limits inheritance to the SDK's platform allowlist (including PATH/HOME for
  executable lookup), rather than copying ambient credentials. Explicit values
  override those defaults. Neither
  mode changes the host process environment or working directory.

Both clients also accept `call_tool(name, arguments, reconnect=False)`. This
requires the currently connected session to remain identical through SDK
admission and refuses before invocation if it is missing or changed. It never
reconnects. The default `reconnect=True` can establish the initial connection,
but a lost connection requires explicit disconnect/connect. This adds no persistent
permission or unscoped HTTP final-send guarantee. Raw SDK results and existing
SDK `MCPError` code/message/data are preserved without a second error mapping.

Client settings participate in connection binding checks. The shared engine
changes binding fingerprints; hosts must not reuse old keys. Require a module release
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

Requires **`mcp>=2.3,<3`**. The official SDK owns negotiation (modern 2026-07-28
with its supported handshake fallback), protocol headers, parameter-header mapping,
and invalid-annotation filtering. SDK 2.3 also preserves explicit structured null.
Our SDK1 field/error compatibility, `logging/setLevel`, arbitrary retry helpers and
circuit-breaker plumbing have been removed. Legacy HTTP+SSE transport is not
supported; SSE responses within Streamable HTTP remain supported by the SDK.

`amplifier_module_tool_mcp.connection.Connection` is reusable without importing
Amplifier Core. Its constructor takes copied configuration/secrets plus optional
extensions, HTTP hooks, async `before_request`, synchronous `incoming_guard` and
per-request `dispatch_guard` callbacks. Await `ready` for protocol/server info,
capabilities and instructions, then use `request`, `all_tools`, `all_resources`,
`all_prompts` and `close`. `interrupt` is an explicitly authorized concurrent call
on the same session; the host decides which tool may use it.

### Modern interactive and extension APIs

These APIs use the existing connection and SDK 2.3 request dispatcher. They do not
start another client, invoke models, open browsers, persist credentials or grant
permission. The host owns presentation, consent, private persistence and execution
policy. Callbacks and remote content are data, not authority to run another tool.

**Elicitation / multi-round-trip requests (2026-07-28):**

```python
from amplifier_module_tool_mcp.interaction import InteractionHandlers, validate_input

async def form(pending, input_id, params):
    # params.message / params.requested_schema are untrusted server content.
    # Return None to defer to an existing host UI, without resuming the RPC.
    return None

result = await connection.invoke_tool(
    "choose", {}, context="host-operation-id",
    handlers=InteractionHandlers(form=form),
)
# Explicitly submit a decision for exactly this pending round:
if result.kind == "input_required":
    result = await connection.resume(
        result.pending.continuation_id,
        {"server-input-id": {"action": "decline"}},
        context="host-operation-id",
    )
```

`InvocationResult.kind` is `complete`, `input_required` or `task`; its fields
include `invocation_id`, `context`, `revision` and respectively `result`, `pending`
or `task`. `PendingInput` exposes typed `input_requests`, a continuation ID, a
local expiry and supported-mode flag. Opaque server `requestState` stays private
inside the connection and is echoed unchanged only on explicit resume. Each
round obtains a fresh SDK request ID; that is **not** an idempotency guarantee.
Repeated/stale/foreign submissions fail locally. Schema failures affect that
call, not unrelated work. `abandon` forgets local input; it does not undo effects.

`InteractionHandlers` supports **form and URL only**. Return SDK `ElicitResult`
or a dictionary with `action: accept|decline|cancel`; accepted forms include
`content`, URL decisions do not. A URL acceptance is navigation consent, not
proof of authorization/payment completion. No URL is opened or prefetched here.
`validate_input(schema, content)` reuses the bounded offline validator without
echoing values in errors. `resolve_inputs` explicitly invokes host callbacks but
does not send a continuation. `invoke_resource` and `invoke_prompt` have the same
round semantics. Deprecated roots and sampling are not advertised or implemented.

Capabilities are narrowed per request to the selected handlers/extensions using
the typed transport adapter, not by mutating shared SDK session state. An optional
`progress` callback receives a `ProgressEvent` bound to invocation/context/round.
Late, duplicate or decreasing progress is ignored; progress never renews the
deadline or proves completion. Per-invocation cancellation leaves unrelated
requests usable. Lost outcomes are never automatically replayed.
Hosts may pass a fresh `DispatchStatus` to an initial invocation. Its `started`
flag becomes true immediately before handing the request to the SDK. A false
flag proves that this invocation was not handed off, not absence of separate
discovery/authentication traffic. A true flag is not a delivery acknowledgement;
transport refusals and lost responses still require conservative handling.

**Tasks (`io.modelcontextprotocol/tasks`, published 2026-07-28):**
`invoke_tool(..., task=True)` accepts either synchronous completion or a flat
modern task handle. No task augmentation is offered for resource/prompt calls.
Use `task_get(handle_id, context=...)`, `task_update(handle_id, responses, ...)`
and `task_cancel(handle_id, ...)`. Update/cancel acknowledgements do not change
the observed status: cancellation may lose a race to completion. `task_get`
returns the original result in the completed detail; `isError` still means a
completed tool execution, not a failed task. Output validation uses the original
captured tool contract, even if discovery later changes.

Handles are bounded, source/context-bound, expire from server creation time and
retain submitted input IDs and uncertain mutation state. `export_task` /
`restore_task` are private host persistence helpers, not global enumeration.
Restoring a known task preserves its existing mutation state. After reconnect,
recover by reading the existing task, never starting the original tool again.
Hosts should honor the current `poll_interval_ms` when scheduling reads.
`known_tasks` lists local handles only; legacy `tasks/list` and `tasks/result`
are not used. Task progress is status/statusMessage, not core call progress.
The 128-slot owner reserves capacity before task-augmented invocation, including
pending input rounds. Expired handles are pruned; at most 32 terminal receipts
are retained, and terminal receipts may yield space to active work. Pruning
changes local retention only, never remote execution. Hosts must not replace a
completed result with a persistence error or replay expired tasks.
The default durable namespace retains exact configuration/authorization/environment
identity. A trusted host may override `durable_source_binding` only when it has
authenticated account attestation; this affects explicit task recovery, never
live invocation/continuation/transport fences. Without that proof, changed
credentials or stdio environment still refuse old task recovery.

**Subscriptions and Events:** `subscribe(SubscriptionOptions(...), callback,
context=...)` supports core list/resource changes and modern task IDs. It validates
the first acknowledgement and accepted subset. `events_list`, `events_poll`,
`events_stream` and `events_watch_poll` implement the official Events Beta
`io.modelcontextprotocol/events` poll and push modes. Webhook-only delivery is
explicitly unsupported; no webhook receiver is advertised.

Push callbacks receive `SubscriptionEvent(subscription_id, context, method,
params)` for active/event/error/heartbeat/terminated notifications. Streams expose
`close()` and `wait()`; they have separate acknowledgement/heartbeat deadlines,
not the ordinary tool timeout. Closing one stream leaves others usable. Queues,
concurrent streams and deduplication history are bounded. Deduplication is per
logical subscription, including explicit `events_reconnect`; it is not global.
Absent/null cursors clear the stored position. Empty polls, gaps and termination
are observable, not silently presented as recovered history. Pollers honor
`nextPollMs` with a configurable floor. Useful `hasMore` backlogs drain
immediately for at most 32 consecutive re-polls before a positive delay.
Empty/duplicate-only replies and cleared cursors take the normal delay, even
when `hasMore` is true. Repeated or cycling opaque cursors are not treated as
termination or errors; this bounds scheduling work without rejecting a valid
long backlog.
Reconnect is explicit observation-only POST, not legacy Last-Event-ID GET or an
application replay. The SDK still owns JSON/SSE parsing and correlation.

**Official Skills:** `skills_list(cursor=...)`, `skills_get(uri)`,
`skills_read_resource(uri)` and optional `skills_directory_read(uri,cursor=...)`
are read-only typed transport methods gated by the extension and resources
capabilities. The Skills bundle owns manifest validation, hashes, paths, loading
and acting-window policy. Metadata keeps the ordinary size limit. Skills resource
responses alone support 16 MiB of raw bytes / up to 512 contents, projecting text
as exact UTF-8/base64 `blob` without newline or Unicode normalization. Their wire
envelope stays below 24 MB for the host's existing 48 MB pipe. Ordinary tool and
resource result limits stay at 1 MB. SDK SSE framing has a finite 100 MiB ceiling
to receive worst-case escaped text before projection; that is not permission to
return a larger ordinary result. The loader enforces aggregate skill limits.

### Native host integration

Before initialization, a host may register `mcp.interactions` as an
`InteractionHandlers` object or a synchronous `factory(server_name)` returning one.
Normal native tool/resource/prompt calls then drive those explicit callbacks
within a whole-interaction deadline. Deferred input raises `InputRequired` with
its typed `pending`, available for explicit resume.

Mount registers `mcp.skills_clients` using the existing connected native clients;
it preserves an already-installed `mcp.skills_policy`. `source_binding` and
`observed_skill(uri)` expose opaque current source identity and exact observed
manifest data for the host to validate with the shared Skills parser. They grant
no consent. `observed_skill_versions(uri)` retains bounded historical manifests
under the same source identity, solely to identify old skill text still in context
and obtain reconsent; it is not proof that an old manifest is currently listed.
The optional dynamically looked-up `mcp.skills_resource_guard` is
async `(server, uri) -> synchronous_recheck | None`, evaluated at actual resource
dispatch. The returned recheck runs immediately before send.

The Skills bundle's shared policy and the owning CLI/Unified adapter must enforce
concrete tool execution, future mounts and context-inheriting children. Registering
an advisory hook alone is not enforcement. Without such host integration the
module refuses skill activation before the body is delivered, while ordinary
safe reads and unrelated calls remain available. Cleanup restores capabilities
only when they still belong to this mount.

Discovery is capability-aware, bounded and paginated (including empty cursors).
Catalogs are connection-local; page `ttlMs` hints, including zero, are honored.
Notifications invalidate catalogs. Expired catalogs are refreshed and compared
as a whole before an operation: unchanged definitions continue, changed definitions
require fresh host review. Native adapters automatically recover unchanged
notifications; changed mounted definitions require remounting the native module.

`schema.validate(schema, value)` uses JSON Schema 2020-12 by default, recognizes
declared supported dialects, refuses network/filesystem reference retrieval, and
bounds size, depth and validation time in a disposable subprocess. This has a
measurable process-start cost; it is not a sandbox or a custom schema engine.
The worker uses the current Python interpreter, `-I` and an absolute trusted
package script, with JSON through pipes. It does not rerun the host's entry point,
require a host main guard, use fork, keep a worker pool, or expose values in
command-line arguments. Both wheel and sdist include the helper. Exact empty
`{}` schemas skip the worker only after input size/depth/node checks; other
schemas always use `jsonschema`.

The default three-second deadline starts before bounded input checks and includes
thread scheduling, interpreter startup, input transfer and validation. Timeout or
cancellation kills and reaps the owned validator; repeated cancellation waits for
cleanup. Cleanup allows a further bounded process/pipe join. This is not a hard
real-time guarantee: Python cannot preempt an OS process-creation call or a stalled
kernel. Validation failures, including after an operation returned, never trigger
an automatic operation replay.

One paired **installed-wheel** Linux ARM64/Python 3.13 run (10 raw samples each,
local inert MCP peer, same interpreter/dependencies) measured these medians:

| Path | Previous multiprocessing worker | Isolated one-shot worker |
|---|---:|---:|
| Small schema validation | 259 ms | 48 ms |
| 750-property schema | 327 ms | 115 ms |
| MCP call, input validation only | 246 ms | 59 ms |
| MCP call, input and output validation | 535 ms | 114 ms |
| Native Core wrapper, input and output | 532 ms | 114 ms |

This fixes host-entry-point import overhead; it does not eliminate validation
cost. The earlier minimal `python -c` probe measured 103 ms per previous-worker
check, while a source-tree MCP/Core benchmark measured 566 ms per check and
1.15 seconds per two-validation call. Different host-import conditions are not
interchangeable baselines. Pathological regex remains bounded, not optimized.
Repeatable raw measurements: `python -m tests.benchmark_validation --samples 10`.

Normal installed/bundled CPython is the supported execution model. An application
using `payload/python/python.exe` is not automatically a frozen executable.
Dependencies must be installed in that interpreter's environment (normally a
virtual environment or bundled site-packages). Isolated mode deliberately excludes
user-site-only and `PYTHONPATH`-only dependencies; missing worker dependencies
produce an actionable error rather than importing ambient directories.
`sys.frozen` executables fail explicitly before worker launch; use a normal Python
installation rather than relaunching an app executable as Python. Actual frozen
app support and Windows behavior are not established by Linux tests.

The `MCP installed Windows portability` workflow is restricted to the explicitly
reviewed `mcp/ci-portability-ccfc` test branch or an exact-candidate manual dispatch,
and has no publication step. It runs
`python tests/run_installed_portability.py --require-windows --output DIR` to check
noneditable wheels outside source, both Windows event-loop policies, repeated
cancellation/no-orphan cases and paired raw costs. Tests use only local MCP fixtures.
The harness retains resolved build/runtime versions, installed source hashes,
raw costs, JUnit counts and partial timeout output. Mandatory real-server,
typed-image, cancellation and no-replay cases must run without skips. Windows
commands enter an owned Job Object before starting test work; timeout cleanup
requires zero active job members. POSIX harness cleanup kills the owned process
group, not arbitrary descendants deliberately escaping it. This is a focused
CPython 3.13 workflow, not qualification of every supported Python release.

`results.wire` preserves aliases, explicit null and extension metadata.
`results.bounded_result` rejects oversized aggregate results rather than truncating
JSON into a misleading value. Native images use Core typed content, with digest/index
references instead of base64 in model text. Audio is bounded raw MCP data, not
claimed native model audio support.

`oauth.create_oauth_provider` delegates discovery, PKCE, issuer/resource checks and
refresh to the SDK through injected storage and redirect/callback handlers.
Configure CIMD or an issuer-bound pre-registered client. New dynamic registration
is refused before dispatch; existing stored client/token records are retained.
`snapshot_oauth_state` / `restore_oauth_state` preserve acquired expiry and discovered
authorization endpoints. Secure storage, explicit login and browser UI remain
host responsibilities.

This is **not full protocol/extension conformance**. Tasks, generic MRTR input
interaction and skills-distribution extensions are not implemented here.
Unsupported interactive tool results fail explicitly without replay.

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
