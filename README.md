# `mcp-local-oauth-gateway`

Expose any local `stdio` **Model Context Protocol (MCP)** server to remote cloud AI clients over Streamable HTTP — protected by single-owner **OAuth 2.1 + PKCE**, strict Dynamic Client Registration (DCR) guardrails, and encrypted state persistence.

**Zero Docker · Zero Redis · Zero custom domains · Cross-platform · 99%+ line & branch coverage · GNU AGPLv3**

---

## Why It Exists

1. **Local `stdio` MCP servers are invisible to cloud AI clients.**  
   Many MCP servers run locally over `stdio` on your machine, while hosted AI apps only speak remote HTTPS with OAuth 2.1. `mcp-local-oauth-gateway` bridges your existing `mcpServers.json` over Streamable HTTP with one command.
2. **Raw tunnels are a security nightmare.**  
   Pointing a public tunnel directly at a local MCP server lets anyone who discovers the URL invoke your tools. This gateway binds strictly to loopback, enforces deny-by-default single-owner GitHub OAuth 2.1 + PKCE, exact redirect-URI parsing, per-IP DCR rate limiting (`10 req/min` + exponential backoff), and LRU-bounded client registration (`20` clients).
3. **Some remote MCP bridges strip inline `ImageContent` blocks.**  
   When a cloud client drops tool-returned screenshots (observed on Gemini Web App), the opt-in `--expose-image-urls` flag preserves the original `ImageContent` untouched and appends a short-lived, 256-bit unguessable `/artifacts/<token>.<ext>` URL (`300s` TTL, `32`-item LRU cap, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`). Sandboxed clients with outbound HTTPS (such as Gemini Tasks) can fetch full-resolution images cleanly.

---

## Quickstart (`uvx`)

1. Create a **GitHub OAuth App** with callback URL `<PUBLIC_URL>/auth/callback`.
2. Export your credentials and launch against any standard `mcpServers.json`:

```bash
export GITHUB_CLIENT_ID="your-client-id"
export GITHUB_CLIENT_SECRET="your-client-secret"

uvx mcp-local-oauth-gateway \
  --public-url https://your-node.your-tailnet.ts.net \
  --config mcpServers.json \
  --owner your-github-login
```

Pass `--expose-image-urls` if your remote AI client strips inline `ImageContent` blocks and supports outbound HTTPS fetches.

### Local `.env` Launcher (From Repo Clone)

```bash
cp .env.example .env
# Fill in GITHUB_CLIENT_ID, GITHUB_CLIENT_SECRET, PUBLIC_URL, GATEWAY_CONFIG, GATEWAY_OWNER
uv run python scripts/start_gateway.py
```

---

## Architecture

```mermaid
flowchart LR
    C["Remote AI Client"] -->|"HTTPS Tunnel"| G["mcp-local-oauth-gateway<br/>(127.0.0.1:9191)"]
    G -->|"OAuth 2.1 + PKCE"| GH["GitHub OAuth IdP"]
    G -->|"Owner-only /mcp"| P["Namespaced ProxyProvider<br/>(+ Media Compression & Artifact URLs)"]
    P -->|"stdio"| U["Upstream MCP Server"]
    G -->|"JSON logs /metrics /healthz"| O["Observability"]
```

---

## Security Invariants & Trade-Offs

- **Loopback-only binding:** Refuses non-loopback `--host` values (`127.0.0.1`, `localhost`, or `::1`).
- **Deny-by-default single-owner auth:** `--owner` is required; an empty allowlist denies everyone.
- **Exact redirect-URI parsing:** Rejects userinfo tricks (e.g. `http://localhost:8080@evil.com/callback`) and empty `redirect_uris`. Default allowlist covers only the 5 empirically verified hosts (`localhost`, `127.0.0.1`, and `oauth-redirect`, `oauth-redirect-sandbox`, `oauth-redirect-test` `.googleusercontent.com`).
- **DCR DoS protection:** `POST /register` enforces `10 req/min` per IP with exponential backoff (`429` + `Retry-After`) and LRU eviction at `20` clients.
- **Encrypted state persistence:** Fernet-encrypted `state.json` written atomically via temp file + `os.fdopen` + `os.replace` using a monotonic generation counter and `asyncio.to_thread` flushing.
- **Child-process environment isolation:** Regression-tested that gateway secrets (`GITHUB_CLIENT_SECRET`, `LOCAL_MCP_GATEWAY_KEY`) do not leak to `stdio` child processes.
- **Safe logging:** Never logs secrets, tokens, authorization codes, `code_verifier`, or raw artifact capability tokens; emits structured JSON `dcr_reject` and `artifact_*` lifecycle events.
- **OpenTelemetry tracing (FastMCP / FastAPI pattern):** Core instruments requests with `opentelemetry-api` (W3C `traceparent` propagation, `mcp.request` / `mcp.tools.call` spans, and `trace_id`/`span_id` log correlation; zero-overhead no-op when unconfigured). Install **`mcp-local-oauth-gateway[otel]`** and set `OTEL_EXPORTER_OTLP_ENDPOINT` to export spans over OTLP HTTP (no heavy `grpcio`).
- **Known trade-off (`/metrics` & `/healthz`):** Both endpoints are unauthenticated. `/metrics` contains no PII or tokens, but `gateway_tool_calls_total{backend,tool}` exposes server and tool names if reachable through your tunnel. Restrict `/metrics` at your reverse proxy or tunnel layer if undesired.

---

## Guides & Compatibility

- **[Tailscale Funnel Setup](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/tailscale-funnel.md)** — free static HTTPS URL without a custom domain or tight rate caps.
- **[Official Blender Lab MCP Setup](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/blender-mcp.md)** — example integration verified end-to-end with live viewport screenshots.
- **[Gemini Web App MCP Client Bridge Limitations](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/docs/gemini-web-mcp-limitations.md)** — empirical matrix covering Chat vs. Tasks, DCR behavior, and `--expose-image-urls`.

---

## Verification

- **Unit & security tests:** In-memory ASGI OAuth 2.1 + PKCE, DCR allowlist, LRU eviction, rate limiting, storage concurrency, artifact capability URLs, and boundary checks.
- **Live `stdio` integration:** Proxying `@modelcontextprotocol/server-everything`, image compression, child-env isolation, and real CLI subprocess E2E.
- **Live HTTPS tunnel & inspector:** Verified with Tailscale Funnel + `@modelcontextprotocol/inspector` (GitHub OAuth 2.1 + PKCE, tool execution, and inline `image/png` rendering).
- **Live cloud client:** Verified with Gemini Apps Developer Mode (Gemini Chat + Gemini Tasks with full-resolution `--expose-image-urls` image fetch).

---

## Development

```bash
uv sync --extra dev

# Tests + branch coverage (enforces >= 99% combined in pyproject.toml)
uv run coverage run -m pytest
uv run coverage report

# Measure AST test-to-production ratios
uv run python scripts/code_ratio.py

# Lint / format
uv run ruff format --check mcp_local_oauth_gateway tests scripts
uv run ruff check mcp_local_oauth_gateway tests scripts

# Build sdist & wheel
uv build
```

Enable the Ruff formatter pre-commit hook:

```bash
git config core.hooksPath .githooks
```

---

## License

Licensed under the **GNU AGPLv3** — see [LICENSE](https://github.com/hsm207/mcp-local-oauth-gateway/blob/main/LICENSE).
