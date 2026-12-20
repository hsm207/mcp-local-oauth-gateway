# Google Gemini Web App — MCP Client Bridge Limitations

**Observed Date:** 2026-12-20  
**Test Environment:** Google Gemini Apps Developer Mode (`https://gemini.google.com/devmode`) → Tailscale Funnel (`https://<node>.<tailnet>.ts.net/mcp`) → `local-mcp-gateway` (GitHub OAuth 2.1 + PKCE, Streamable HTTP) → `@modelcontextprotocol/server-everything` (`stdio`)  
**Tools Tested:** 22 of 23 (`everything_get-env` intentionally skipped so gateway process environment variables were not sent into chat)

> **Purpose:** Record empirical platform limitations observed in Google Gemini's hosted MCP client bridge as of **2026-12-20**, clearly separating upstream client-bridge behavior from `local-mcp-gateway` behavior. Re-test this matrix when Google updates Gemini Custom Connected Apps.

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

| Tool | What `local-mcp-gateway` Returned (Verified via ASGI Probe) | What Reached the Gemini Model | Dropped |
| --- | --- | --- | --- |
| `everything_get-tiny-image` | `['text', 'image', 'text']` (`mimeType="image/png"`, `b64_len=1716`) | `"Here's the image you requested:\nThe image above is the MCP logo."` | `image` block |
| `everything_get-resource-links` | `['text', 'resource_link', 'resource_link', ...]` | `"Here are 3 resource links to resources available in this server:"` | All `resource_link` blocks |
| `everything_gzip-file-as-resource` | `['resource_link']` (zero `text` blocks) | `{}` (empty object) | Entire `resource_link` block |

### Impact on ADR-07 & Blender 5.1+ Workflows
- `local-mcp-gateway`'s `MediaCompressionMiddleware` (ADR-07) **is spec-compliant** and delivers both untouched small PNGs and compressed JPEGs cleanly over `/mcp` (verified in Tier 2 tests and our direct ASGI probe).
- However, as of **2026-12-20**, Gemini Web's Custom Connected Apps bridge strips `ImageContent` blocks before they reach the model. Until Google maps MCP `image` blocks to multimodal model inputs, Gemini Web cannot directly see tool-returned viewport renders over Custom Connected Apps (whereas MCP Inspector and other multimodal MCP clients receive them intact).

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

All three hosts are allowlisted by default in `local_mcp_gateway/defaults.py`.
