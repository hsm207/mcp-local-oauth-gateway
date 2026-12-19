# `mcp-local-oauth-gateway`

A local-first, single-owner Python gateway that bridges local stdio **Model Context Protocol (MCP)** servers (e.g. Blender 5.1+, `@modelcontextprotocol/server-everything`) to cloud-hosted **Remote AI Clients** (e.g. Google Gemini Custom Connectors) over Streamable HTTP — hardened with **OAuth 2.1 + PKCE**, GitHub identity verification, strict Dynamic Client Registration (DCR) guardrails, and encrypted persistence.

**Zero Docker · Zero Redis · Zero domains required · GNU AGPLv3**

---

## Architecture

```mermaid
flowchart LR
    C["Remote AI Client<br/>(Gemini / MCP Inspector)"] -->|"HTTPS Tunnel"| G["local-mcp-gateway<br/>(127.0.0.1:9191)"]
    G -->|"OAuth 2.1 + PKCE"| GH["GitHub OAuth IdP"]
    G -->|"Owner-only /mcp"| P["Namespaced ProxyProvider<br/>(+ Media Compression >250 KB)"]
    P -->|"stdio"| U["Upstream MCP Server<br/>(Blender 5.1+, server-everything)"]
    G -->|"JSON logs /metrics /healthz"| O["Observability"]
```

### Bounded Contexts & Ubiquitous Language
- **Owner** — The single authorized human identity (configured via `--owner`, deny-by-default).
- **Remote AI Client** — Cloud AI client discovering `/.well-known/oauth-authorization-server` and registering via `POST /register`.
- **Upstream MCP Server** — Local stdio MCP server the Owner already has working locally before exposing it.
- **Client Onboarding & Access Controlling *(Core)*** — Exact URI-parsed DCR allowlist, 20-client LRU eviction, `10 req/min per IP` rate limiting with exponential backoff, and fail-closed `401`/`403` authorization.
- **Tool Request Proxying *(Supporting)*** — Namespaced forwarding (`<server>_<tool>`), fail-fast on unreachable upstream (no hidden retries), and internal media compression policy (`>250 KB`, JPEG quality `80`, max `1600px`, strictly-smaller guard, never mutating shared content lists).
- **Observability Recording *(Supporting)*** — Correlated `X-Request-ID`, structured JSON logs, Prometheus `/metrics`, and concurrent `/healthz` readiness probes (`5.0s` default timeout).

---

## Security Invariants & Honest Trade-Offs

- **Loopback-only binding:** Refuses non-loopback `--host` values (must be `127.0.0.1`, `localhost`, or `::1`).
- **Deny-by-default single-owner auth:** `--owner` is required; an empty allowlist denies everyone.
- **Exact redirect-URI parsing:** Rejects userinfo tricks (e.g. `http://localhost:8080@evil.com/callback`) and empty `redirect_uris`.
- **DCR DoS protection:** `POST /register` enforces **10 req/min per IP** with exponential backoff (`429` + `Retry-After`), paired with **LRU eviction at 20 clients** (to prevent permanent lockout via hard-refuse).
- **Encrypted state persistence:** Fernet-encrypted `state.json` written atomically via temp file + `os.fdopen` + `os.replace`, with a lock-protected monotonic generation counter and `asyncio.to_thread` flushing so async handlers never block the event loop.
- **Safe logging:** Never logs `client_secret`, `code_verifier`, authorization codes, or tokens; truncates untrusted raw `redirect_uri` values.
- **Known trade-off (`/metrics` & `/healthz`):** Both operational endpoints are currently unauthenticated. `/metrics` contains no PII or tokens, **but `gateway_tool_calls_total{backend,tool}` exposes local server and tool names** if reachable through your tunnel. Consider restricting `/metrics` to non-tunnel / loopback requests at your reverse proxy or tunnel layer.
- **Upstream lifecycle boundary:** Ensuring an `Upstream MCP Server` runs cleanly locally is the Owner's responsibility. Runtime calls delegate stdio transport to FastMCP's `ProxyProvider` and fail fast on disconnect; `local_mcp_gateway/supervisor.py` remains available as a standalone cross-platform config/supervision utility.

---

## Quickstart

### 1. Install (with `uv`)
```bash
uv sync --extra dev
```

### 2. Configure `mcpServers.json`
```json
{
  "mcpServers": {
    "everything": {
      "command": "npx",
      "args": ["-y", "@modelcontextprotocol/server-everything", "stdio"]
    }
  }
}
```

### 3. Run the Gateway
Create a GitHub OAuth App (callback URL: `<PUBLIC_URL>/auth/callback`), export its credentials, and start the gateway:

```bash
export GITHUB_CLIENT_ID="your-client-id"
export GITHUB_CLIENT_SECRET="your-client-secret"

uv run local-mcp-gateway \
  --public-url https://your-static-tunnel.example.com \
  --config mcpServers.json \
  --owner your-github-login
```

---

## Development & Verification

```bash
# Run full test suite with branch coverage (no omissions / no pragma: no cover)
uv run coverage run -m pytest
uv run coverage report

# Measure AST test-to-production code ratios
uv run python scripts/code_ratio.py

# Build wheel & sdist
uv build
```

A Ruff formatter pre-commit hook lives in `.githooks/pre-commit`:
```bash
git config core.hooksPath .githooks
```

---

## Verification Tiers

- **Tier 1 (Unit & Security):** In-memory ASGI security, OAuth 2.1 + PKCE, DCR allowlist, LRU eviction, rate limiting, storage concurrency, and Clean Architecture boundary tests.
- **Tier 2 (Integration):** Live stdio proxy against `@modelcontextprotocol/server-everything`, image compression, and real CLI subprocess E2E.
- **Tier 3 (Pending — requires live tunnel):** Connect `@modelcontextprotocol/inspector` to your live HTTPS tunnel URL and verify `/.well-known` discovery, GitHub OAuth + PKCE login, and interactive tool execution.
- **Tier 4 (Pending — requires Gemini DevMode):** Stage in Gemini Apps Developer Mode (`server-everything`, then Blender 5.1+).

---

## License

Licensed under the **GNU AGPLv3** — see [LICENSE](LICENSE).
