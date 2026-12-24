# `mcp-local-oauth-gateway`

[![CI](https://github.com/hsm207/mcp-local-oauth-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/hsm207/mcp-local-oauth-gateway/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/mcp-local-oauth-gateway)](https://pypi.org/project/mcp-local-oauth-gateway/)
[![Python](https://img.shields.io/pypi/pyversions/mcp-local-oauth-gateway)](https://pypi.org/project/mcp-local-oauth-gateway/)
[![License](https://img.shields.io/badge/license-AGPL--3.0--or--later-blue.svg)](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/LICENSE)
[![Glama](https://glama.ai/mcp/servers/hsm207/mcp-local-oauth-gateway/badges/score.svg)](https://glama.ai/mcp/servers/hsm207/mcp-local-oauth-gateway)

Use your local `stdio` or loopback Streamable HTTP MCP servers from cloud AI apps over Streamable HTTP. Only one GitHub account can sign in: yours. Access uses OAuth 2.1 with PKCE.

> **Example:** Blender ships an official local `stdio` MCP server, and the Gemini web app accepts custom MCP servers, but only over HTTPS with OAuth. This gateway connects the two, so you can drive Blender from Gemini without changing Blender's server.

**Who it's for:** developers and AI power users who run an MCP server locally and want to call its tools from a cloud AI app.

| Before | After |
| --- | --- |
| Works only in local desktop clients | Works in any remote OAuth 2.1 MCP client (such as ChatGPT, Meta Muse, or the Gemini web app) |

---

## Why It Exists

1. **Local `stdio` servers are invisible to cloud AI apps.**  
   Hosted clients speak HTTPS over Streamable HTTP, not local standard I/O. The gateway bridges any server in your `mcpServers.json` with one command, after a one-time GitHub OAuth App and tunnel setup.
2. **Raw tunnels leave your tools open to anyone.**  
   Pointing a public tunnel straight at a local server lets whoever finds the URL run your tools. The gateway binds only to loopback and checks that the caller is your GitHub account.
3. **Your server stays unchanged.**  
   Cloud clients expect OAuth 2.1, PKCE, and Dynamic Client Registration (automatic client sign-up), and they do not all behave the same way. The gateway handles that protocol for you, so your `stdio` server needs no fork and keeps working locally.

---

## How It Differs

- **Unlike enterprise OAuth stacks,** the gateway starts with one `uvx` command and keeps encrypted state on your machine. You need no Docker, Traefik, Redis, or Kubernetes.
- **Unlike built-in tool suites,** the gateway bridges any local `stdio` or loopback Streamable HTTP server (such as Blender) listed in your `mcpServers.json`.
- **Unlike bare `stdio` wrappers,** the gateway keeps its own credentials out of `stdio` child processes, rate-limits and prunes dynamic client registrations, and restricts OAuth redirects to an allowlist.
- **Unlike plain proxies,** the gateway compresses large images, serves opt-in download URLs for clients that strip inline images, exposes `/healthz` and `/metrics`, and optionally exports OpenTelemetry traces.
- **Unlike gateways built for one AI app,** the gateway works in live tests with ChatGPT, Meta Muse, and the Gemini web app.

---

## Quickstart

1. Get a public HTTPS URL for your machine (see the [Tailscale Funnel guide](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/tailscale-funnel.md)).
2. Create a **GitHub OAuth App** with callback URL `<PUBLIC_URL>/auth/callback`.
3. Export your credentials and start the gateway with an `mcpServers.json` file:

```bash
export GITHUB_CLIENT_ID="your-client-id"
export GITHUB_CLIENT_SECRET="your-client-secret"

uvx mcp-local-oauth-gateway \
  --public-url https://your-node.your-tailnet.ts.net \
  --config mcpServers.json \
  --owner your-github-login
```

If your cloud client strips inline images but can fetch HTTPS URLs, pass `--expose-image-urls`. See [Gemini Web App MCP Client Bridge Limitations](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/gemini-web-mcp-limitations.md) for details.

Create `mcpServers.json` with **exactly one** upstream server. Each entry needs an explicit `stateful` boolean:

```json
{
  "mcpServers": {
    "blender": {
      "command": "blender-mcp",
      "stateful": true
    }
  }
}
```

Use `"command"` for `stdio` or a loopback `"url"` for Streamable HTTP (with optional `"headers"`). Config loading fails if `mcpServers` has zero or more than one entry, or if `stateful` is missing or not a boolean. One gateway serves one HTTP session mode, so run one gateway per upstream server. Separate gateways also give each connector a clear name in cloud clients, especially the Gemini web app, where generic names can confuse tool routing. To run Blender and Chrome Launcher at the same time, follow [Run Multiple MCP Servers](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/multiple-mcp-servers.md).

### `stateful: false` vs `stateful: true`

| Upstream | `stateful: false` | `stateful: true` |
| --- | --- | --- |
| `stdio` (`command`) | Starts a new child process for each RPC call. In-memory state is lost between calls, and each call pays child startup cost. | Keeps one child process alive for each downstream MCP connection. In-memory state persists across calls, and later calls skip startup cost. |
| Streamable HTTP (`url`) | Opens a new upstream session (`initialize` to `Mcp-Session-Id`) for each RPC call. Per-session upstream state is lost between calls. | Keeps one upstream `Mcp-Session-Id` session for each downstream MCP connection. Per-session upstream state persists across calls. |

**Cloud-client reconnect and restart:** With `stateful: false`, the next call starts fresh, so a dropped cloud connection or gateway restart leaves no gateway session to expire. With `stateful: true`, a dropped connection, session expiry, or gateway restart closes the kept upstream session; the client must initialize a new session before more tool calls. Choose `stateful: true` when an upstream keeps state across calls (for example browser automation) or needs a persistent `stdio` child. Choose `stateful: false` when the upstream is request/response only or when reconnect and restart recovery matter more than startup cost.

## Alternative: Run from a Repo Clone

Use this if you cloned the repository and prefer configuring credentials in a `.env` file:

```bash
cp .env.example .env
# Fill in GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, PUBLIC_URL, GATEWAY_CONFIG, GATEWAY_OWNER
uv run python scripts/start_gateway.py
```

---

## Architecture

```mermaid
flowchart LR
    C["Remote AI Client<br/>(e.g. Gemini web app)"] -->|"HTTPS Tunnel<br/>(e.g. Tailscale Funnel)"| G["mcp-local-oauth-gateway<br/>(127.0.0.1:9191)"]
    G <-->|"OAuth 2.1 + PKCE"| GH["GitHub OAuth"]
    G -->|"stdio"| U["Upstream MCP Server<br/>(e.g. Blender)"]
    G -.->|"JSON logs, /metrics,<br/>/healthz, OTLP"| O["Monitoring (optional)"]
```

---

## Security

- **Loopback only.** The server refuses non-loopback `--host` values. Public traffic reaches it only through a tunnel or reverse proxy you run.
- **Owner only.** `--owner` is required. Any GitHub login that does not match is denied.
- **No secret leaks to child servers.** The gateway keeps its own credentials (such as `GITHUB_CLIENT_SECRET` and `LOCAL_MCP_GATEWAY_KEY`) out of upstream `stdio` environments.
- **Safe logs.** Logs never include secrets, tokens, authorization codes, `code_verifier` values, or raw artifact URLs or tokens.

See [docs/security.md](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/security.md) for redirect-URI rules, registration rate limits, encrypted state storage, artifact URLs, and known trade-offs.

---

## Observability

- **Structured JSON logs:** Lifecycle events and errors go to stdout as JSON with `trace_id` and `span_id` fields when tracing is active.
- **OpenTelemetry tracing:** Core code depends only on `opentelemetry-api`, which does nothing when unconfigured. It propagates W3C `traceparent` headers across `mcp.request` and `mcp.tools.call` spans. Install **`mcp-local-oauth-gateway[otel]`** and set `OTEL_EXPORTER_OTLP_ENDPOINT` to export spans over OTLP HTTP.
- **`/metrics` and `/healthz`:** Both endpoints are unauthenticated for local probes and scrapers. Anyone with your public URL can see which server and tool names you called and how often, but not your arguments, outputs, or tokens. Restrict `/metrics` at your tunnel or reverse proxy if you want those names private.

---

## Guides & Compatibility

- **[Security Model & Details](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/security.md):** Redirect-URI rules, DCR limits, encrypted state storage, and `--expose-image-urls` security invariants.
- **[Tailscale Funnel Setup](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/tailscale-funnel.md):** Free static HTTPS URL without a custom domain or tight rate caps.
- **[Run Multiple MCP Servers](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/multiple-mcp-servers.md):** Worked example that exposes Blender and Chrome Launcher at the same time with two gateways and two Tailscale sidecars.
- **[Official Blender Lab MCP Setup](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/blender-mcp.md):** Worked example with live viewport screenshots.
- **[Gemini Web App MCP Client Bridge Limitations](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/gemini-web-mcp-limitations.md):** Empirical matrix for Chat vs. Tasks, DCR behavior, and the opt-in `--expose-image-urls` workaround for clients that strip inline `ImageContent` blocks.
- **[Roadmap](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/ROADMAP.md):** Planned post-`v0.1.0` work (additional identity providers such as Google, and DCR rate-limiter hardening).

---

## Verification

- **Unit and security suite:** In-process HTTP tests cover OAuth 2.1 + PKCE, redirect-URI allowlisting, LRU eviction, rate limiting, storage concurrency, artifact URLs, and boundary checks.
- **Live `stdio` integration:** Tested against `@modelcontextprotocol/server-everything`, including image compression, child-env isolation, and full CLI subprocess startup.
- **Live HTTPS tunnel and inspector:** Verified with Tailscale Funnel and `@modelcontextprotocol/inspector` (GitHub OAuth 2.1 + PKCE, tool execution, and inline `image/png` rendering).
- **Live cloud clients:** Verified with **ChatGPT** (`chatgpt.com`, CIMD + OAuth 2.1 + PKCE, W3C `traceparent`, Blender tool calls, and native inline `ImageContent` rendering), **Meta Muse** (`agent.meta.ai`, DCR + OAuth 2.1 + PKCE, Blender tool calls, and native inline `ImageContent` rendering), and **Gemini Apps Developer Mode** (Gemini Chat for standard text tools, and Gemini Tasks fetching full-resolution images through `--expose-image-urls`).

---

## Development

```bash
uv sync --extra dev

# Tests + branch coverage (enforces >= 99% combined in pyproject.toml)
uv run coverage run -m pytest
uv run coverage report

# Measure AST test-to-production ratios
uv run python scripts/code_ratio.py

# Lint and format
uv run ruff format --check mcp_local_oauth_gateway tests scripts
uv run ruff check mcp_local_oauth_gateway tests scripts

# Build sdist and wheel
uv build
```

Enable the Ruff formatter pre-commit hook:

```bash
git config core.hooksPath .githooks
```

---

## License

Licensed under the **GNU AGPLv3**. See [LICENSE](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/LICENSE).

<!-- mcp-name: io.github.hsm207/mcp-local-oauth-gateway -->
