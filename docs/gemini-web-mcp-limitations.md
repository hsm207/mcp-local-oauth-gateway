# Google Gemini Web App — MCP Client Bridge Limitations

**Observed Date:** 2026-12-20  
**Test Environment:** Google Gemini Apps Developer Mode (`https://gemini.google.com/devmode`) → Tailscale Funnel (`https://<node>.<tailnet>.ts.net/mcp`) → `mcp-local-oauth-gateway` (GitHub OAuth 2.1 + PKCE, Streamable HTTP) → `@modelcontextprotocol/server-everything` (`stdio`)  
**Tools Tested:** 22 of 23 (`everything_get-env` intentionally skipped so gateway process environment variables were not sent into chat)

> **Purpose:** Record empirical platform limitations observed in Google Gemini's hosted MCP client bridge as of **2026-12-20**, clearly separating upstream client-bridge behavior from `mcp-local-oauth-gateway` behavior. Re-test this matrix when Google updates Gemini Custom Connected Apps.

---

## Summary Scoreboard

| Category | Count | Outcome |
| --- | ---: | --- |
| Standard unidirectional tools (`tools/call` returning text/JSON/notifications) | **14 / 22** | **Passed** (`200 OK` end-to-end) |
| Client-capability-gated tools (`elicitation`, `roots`, `sampling`, `extensions`) | **8 / 22** | **Rejected** (undeclared client capabilities) |
| Skipped for secret safety (`everything_get-env`) | **1 / 23** | Intentionally not called in Gemini |

---

## 1. Non-Text Content Blocks Are Stripped (`image`, `resource_link`)

Google's hosted MCP bridge currently flattens the MCP `tools/call` `content[]` array into plain text before passing tool outputs to the Gemini model:

| Tool | What `mcp-local-oauth-gateway` Returned (Verified via ASGI Probe) | What Reached the Gemini Model | Dropped |
| --- | --- | --- | --- |
| `everything_get-tiny-image` | `['text', 'image', 'text']` (`mimeType="image/png"`, `b64_len=1716`) | `"Here's the image you requested:\nThe image above is the MCP logo."` | `image` block |
| `everything_get-resource-links` | `['text', 'resource_link', 'resource_link', ...]` | `"Here are 3 resource links to resources available in this server:"` | All `resource_link` blocks |
| `everything_gzip-file-as-resource` | `['resource_link']` (zero `text` blocks) | `{}` (empty object) | Entire `resource_link` block |

### Impact on Image Compression & Visual Workflows
- `mcp-local-oauth-gateway`'s `MediaCompressionMiddleware` **is spec-compliant** and delivers both untouched small PNGs and compressed JPEGs cleanly over `/mcp` (verified in integration tests, our direct ASGI probe, and live in MCP Inspector).
- Even in **Gemini Tasks**, native `ImageContent` blocks are dropped as a blanket `type: "image"` filter (confirmed with `blender_get_screenshot_of_area_as_image` returning `{}` both at full resolution and with `size_limit_in_bytes=15000`).

### Verified Workaround (`--expose-image-urls`, 2026-12-20)
Start the gateway with **`--expose-image-urls`** (or `EXPOSE_IMAGE_URLS=1` in `.env`). For every `ImageContent` block, `ImageArtifactLinkMiddleware` preserves the original `ImageContent` untouched and appends a JSON `TextContent` block:

```json
{"image_url": "https://<node>.<tailnet>.ts.net/artifacts/<256-bit-token>.png", "mime_type": "image/png", "bytes": 245164, "expires_in_seconds": 300}
```

#### Client Mode Comparison

| Client Mode | Native `ImageContent` | `--expose-image-urls` (`image_url` fetch) | Notes |
| --- | --- | --- | --- |
| **Gemini Tasks** | Stripped (`{}`) | **Works (full-res PNG)** | Python sandbox has outbound HTTPS; fetched `245,164`-byte `image/png` (`31 s` after store → `artifact_served 200 OK`) and accurately read viewport UI panels, lighting wireframes, and framing |
| **Gemini Chat** | Stripped (`{}`) | **Not supported** | No Python sandbox or outbound URL-fetching tool; receives the JSON `image_url` text block cleanly but cannot download the PNG (may mistakenly assume no native `image` block was sent) |
| **MCP Inspector / spec-compliant clients** | **Works intact** | Preserved untouched | Original `ImageContent` is never removed (`[*content, *appended]`) |

- **Security invariants:** Opt-in only (disabled by default), `secrets.token_urlsafe(32)` tokens, strict image MIME allowlist (`png`/`jpg`/`webp`/`gif`), `300s` default TTL, `32`-item LRU cap, `Cache-Control: no-store`, `X-Content-Type-Options: nosniff`, fail-closed `404` on unknown/expired tokens, and token-free structured JSON lifecycle logs (`artifact_stored`, `artifact_served`, `artifact_miss`, `artifact_evicted` + `gateway_artifact_events_total`).
- **Gemini Tasks prompt note:** Include *"Check the Local Mcp Gateway tool list"* when switching upstream servers so Tasks refreshes its cached tool list instead of relying on session memory.

---

## 2. Optional / Bidirectional MCP Client Capabilities Not Declared

During `initialize`, Google's hosted MCP client bridge operates as a unidirectional core tool-calling client (`tools/list`, `tools/call`) and does **not** declare optional bidirectional or `2026-07-28` capabilities:

| Tool | Error in Gemini | Undeclared Capability |
| --- | --- | --- |
| `everything_trigger-elicitation-request` | `INTERNAL_ERROR` — missing `elicitation` (`form`) | `elicitation.form` |
| `everything_trigger-multi-step-elicitation` | `INTERNAL_ERROR` — missing `elicitation` (`form`) | `elicitation.form` |
| `everything_trigger-url-elicitation` | `INTERNAL_ERROR` — missing `elicitation` (`url`) | `elicitation` |
| `everything_trigger-elicitation-request-async` | `INTERNAL_ERROR` — missing `extensions, elicitation` | `extensions`, `elicitation` |
| `everything_get-roots-list` | `INVALID_REQUEST` — `Tool get-roots-list not found` | `roots` |
| `everything_trigger-sampling-request` | `INVALID_REQUEST` — `Tool trigger-sampling-request not found` | `sampling` |
| `everything_simulate-research-query` | `INVALID_REQUEST` — `Tool simulate-research-query not found` | `extensions` (`io.modelcontextprotocol/tasks`) |
| `everything_trigger-sampling-request-async` | `INVALID_REQUEST` — `Tool trigger-sampling-request-async not found` | `extensions`, `sampling` |

---

## 3. Header Mirroring (`x-mcp-header`) Not Active

Calling `everything_get-header-params` with `region="eu-central"` returned `regionHeader: null`, showing the hosted bridge does not mirror `x-mcp-header` parameters into HTTP headers (`Mcp-Param-Region`).

---

## 4. DCR Redirect URI Behavior (Verified Requirement)

When registering via `POST /register` (RFC 7591), Google Gemini Custom Connected Apps sends **6** redirect URIs across **3** Google-owned hosts (even though the UI's *"Copy redirect URI"* button only displays the first production URI):

- `https://oauth-redirect.googleusercontent.com/r/...` and `/a/...`
- `https://oauth-redirect-sandbox.googleusercontent.com/r/...` and `/a/...`
- `https://oauth-redirect-test.googleusercontent.com/r/...` and `/a/...`

All three hosts are allowlisted by default in `mcp_local_oauth_gateway/defaults.py`.

---

## 5. Long-Chat Context Compression Drops Custom MCP Connectors

**Observed Date:** 2026-12-21

During a long Blender session, Gemini's background context compression silently detached the custom MCP connector. Gemini then reported that its connection to Blender had dropped even though `mcp-local-oauth-gateway` remained healthy and continued serving `tools/list` (`200 OK`).

- **Symptom:** Gemini says it cannot reach the connected app or that the integration tool is unavailable mid-conversation.
- **Workaround (keeps chat context):** Mention the connector with `@<ConnectorName>` (for example, `@Blender go ahead!`). This forces Gemini to re-attach the custom MCP connector, re-run `tools/list`, and resume in the same conversation. (Observed **2026-12-22**.)
- **Fallback:** If `@<ConnectorName>` does not re-attach it, start a fresh chat. Your local gateway and OAuth session do not need to be restarted.
- **Scheduled actions and subagent completions (observed 2026-12-30):** Scheduled-action runs and turns triggered when Gemini background subagents finish can drop the custom MCP connector the same way; re-mentioning `@<ConnectorName>` via the inline autocomplete menu re-attaches it.

---

## 6. Separate Discovery & Tool-Execution Worker Pools (`stateful: true`)

**Observed Date:** 2026-12-22

With `stateful: true` (`stateless_http=False`), Gemini works reliably and automatically recovers from missing/stale session IDs, but uses two separate Google backend pools:

- **Discovery poller (`192.178.10.x`):** Reuses its `Mcp-Session-Id` across `tools/list` polls (`16–34 ms`). If it hits a `400` without a session ID, it automatically re-runs `initialize` → `notifications/initialized`.
- **Tool-execution worker (`108.177.78.x`):** Runs a fresh `initialize` → `notifications/initialized` → `tools/call` per call.
- **Stale `Mcp-Session-Id` after gateway restart (observed 2026-12-30):** Tool execution hits `404` (`Session not found`), retries unauthenticated (`401`), and stops after **2 attempts**, even while the discovery poller recovers on its own.

**Impact:** Fast and clean for servers whose state lives outside the MCP child process (such as Blender), though truly stateful `stdio` servers (such as browser automation) may still lose in-memory state between Gemini tool calls because each execution worker opens a new session. Parallel `tools/call` batches against stateful servers can also hit `404` / session-terminated races (call tools sequentially, 1 at a time).
