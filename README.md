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

## Using Skills from a configured MCP connection (dated Beta profile)

Configure the server **once**, in the usual host-owned MCP configuration. On
Core hosts with contributor support, tool-mcp offers `io.modelcontextprotocol/skills`
during ordinary negotiation with eligible servers. It does **not** list skills,
fetch files, or open a second connection at mount. To restrict only Skills,
set `skills_servers: [docs]` in the **tool-mcp module config**. Omit it for all
eligible connections, or use `skills_servers: []` for none. The list narrows
existing admission: it cannot enable a project file or a disconnected server.
Other tools, resources and prompts keep their existing admission and discovery.

For a compatible consumer, `await coordinator.collect_contributions("mcp.skills.providers")`
returns live providers. A provider's `servers()` returns host-assigned labels;
`bind(label)` returns the **same object** while that session and its authority
remain current. On this object, `await list_page(cursor=None)`, `await get(uri)`
and `await read(uri)` return complete wire-result dictionaries for `skills/list`,
`skills/get` and `resources/read`, respectively. URIs are arguments to that
server, not URLs fetched by the host. The provider does not expose the manager,
credentials, arbitrary RPC, or a new model tool. Consumers own consent, manifest
verification, cache lifetimes and any acting-window policy; discovery grants none
of those permissions.

Skills requires modern negotiation, a peer declaring both Skills and Resources,
and a demonstrably current connection. SDK 1.x and handshake-era servers still
work for ordinary MCP operations, but contribute no Skills. For stdio the
binding is to one spawned process and its captured configuration. For HTTP the
supported case is one static HTTPS endpoint (or numeric loopback HTTP) with
fixed headers, including an explicitly configured static cookie. Bound HTTP
operations accept uncompressed JSON replies: up to **4 MiB** for `skills/list`
and `skills/get`, and **100 MiB** for `resources/read`. The latter allows a
16 MiB raw skill even with base64 expansion or worst-case six-byte JSON text
escapes, plus 4 MiB of envelope overhead. Bounds count bytes actually received,
not `Content-Length`; correlation and connection authority are checked before
SDK dispatch. Dynamic auth, redirects, server-issued cookies, streaming and
legacy sessions do not provide that guarantee. Such
traffic can disqualify Skills without being blocked for ordinary operations.
Server definitions with unrecognized settings are not assumed safe for Skills.
Disconnect, cleanup, or observed authority drift invalidates old handles and
discards late results; a fresh connection must negotiate again. Neither
transport attests to which user an upstream service associates with an
unchanged credential. This is a **host-side connection adapter, not a Skills
server**. The companion consumer is tracked in
[amplifier-bundle-skills #90](https://github.com/microsoft/amplifier-bundle-skills/pull/90);
see its [support profile](https://github.com/microsoft/amplifier-bundle-skills/blob/main/modules/tool-skills/README.md).
Released tool-mcp alone does not supply the paired channel.

This adapter profile, reviewed 2026-12-04, targets the dated **Beta** document
[Skills working specification at `c040fe23`](https://github.com/modelcontextprotocol/ext-skills/blob/c040fe23ec084fbb540390f994a50c8c75e72f7b/specification/beta/skills.mdx)
and the [official overview](https://modelcontextprotocol.io/extensions/skills/overview),
over base revision 2026-07-28. SEP-2640 is Final; that does not make this
implementation full extension conformance. It transports complete result dictionaries and
requires `resultType: "complete"`, integer `ttlMs`, and `cacheScope: "public"` or
`"private"` on list/get/read. The SDK normalizes negative TTLs to zero. It
neither caches results nor treats freshness as integrity. Required request
metadata and HTTP mirrors (`Mcp-Method`, protocol version, and `Mcp-Name` for
`resources/read`, including encoded non-ASCII URIs) are supplied by the SDK.
Direct lookup does not require prior listing or the `skill://` scheme.

Only inspected/tested **MCP SDK 2.3.0** uses the opt-in linear-time UTF-8
stdio reader and its private SDK lifecycle helpers. Other SDK releases retain
normal stdio without offering Skills; no second process is spawned. On 2.3.0,
the 100 MiB frame ceiling applies only after the peer declares modern Skills
and Resources; unnegotiated, declined and legacy traffic retains ordinary
uncapped framing. After parsing, list/get results additionally have a 4 MiB
canonical JSON size limit. Large reads are not reserialized for counting.
These are wire/post-parse limits, **not RSS or peak-memory guarantees**.
Process spawning, serialization and shielded shutdown retain SDK policy without
changing SDK globals. Real HTTP/socket and subprocess
regressions exercise 512-file manifests totaling exactly 16 MiB, with base64
and worst-case escaped text, including an unlisted non-`skill://` skill.

These are finite interoperability bounds, not a claim to accept arbitrarily
large catalogs, metadata, URIs, JSON whitespace, or envelopes. A server must
page catalogs to fit the 4 MiB page allowance; even one exceptionally large
frontmatter/manifest can exceed it. A consumer must still enforce the raw
16 MiB/512-file limits and all manifest, digest, frontmatter, origin, consent
and cache rules. This adapter does not activate content, execute skill files,
or call the optional directory-read method; dynamic entries remain data that
the consumer may refuse. SSE replies are not supported by this static Skills
profile, so it is not full base Streamable HTTP conformance.

Optional paired-checkout integration (requires the companion consumer checkout;
absence skips rather than proving support), from this repository:

```bash
PYTHONPATH="../amplifier-bundle-skills/modules/tool-skills:." python -m pytest tests/test_paired_skill_limits.py -q
```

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
