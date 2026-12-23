# Official Blender Lab MCP Setup

Guide for exposing the official **Blender Lab MCP** server (`blender_mcp`) through `mcp-local-oauth-gateway` over OAuth 2.1 + PKCE and Tailscale Funnel.

> **Upstream lifecycle boundary:** Ensure Blender and its MCP add-on are working locally before starting the gateway. The gateway delegates stdio transport to FastMCP's `ProxyProvider` and fails fast if Blender disconnects.

---

## 1. Clone & Warm the MCP Server Environment

Clone the official repository and prepare its `uv` virtual environment:

```powershell
git clone https://projects.blender.org/lab/blender_mcp.git C:\path\to\blender_mcp
uv --directory C:\path\to\blender_mcp\mcp sync
```

---

## 2. Enable the Add-on Inside Blender

1. Open **Blender** (verified on `5.3.1`).
2. Go to **Edit → Preferences → System → Network** and enable **Allow Online Access**.
3. Install/enable the official Blender MCP add-on.
   - With `use_autostart` enabled (default), the add-on automatically listens on `127.0.0.1:9876` about 1 second after Blender opens.

---

## 3. Configure `mcpServers.json`

Point `GATEWAY_CONFIG` in your `.env` to a JSON config launching `blender-mcp` over stdio:

```json
{
  "mcpServers": {
    "blender": {
      "command": "C:\\Users\\<user>\\.local\\bin\\uv.exe",
      "stateful": false,
      "args": [
        "--directory",
        "C:\\path\\to\\blender_mcp\\mcp",
        "run",
        "blender-mcp"
      ]
    }
  }
}
```

- **`stateful` choice:** The gateway requires an explicit `stateful` boolean. Blender keeps scene state in the Blender app, so `stateful: false` keeps the per-call child behavior. See the README trade-off table to choose `stateful: true` instead.
- **Headless CLI tools (`*_for_cli`):** These require a `BLENDER_PATH` environment variable pointing to your `blender.exe`. Live viewport/scene tools work without it.
- **Noisy validation warnings:** FastMCP v2 probes `server/discover` before falling back to standard `ListToolsRequest` / `CallToolRequest`. Because `blender-mcp` currently pins `mcp<2`, those Pydantic warnings in stderr are harmless.

---

## 4. Verify Over HTTPS + OAuth 2.1

1. Start the gateway with [tailscale-funnel.md](tailscale-funnel.md) active:
   ```bash
   uv run python scripts/start_gateway.py
   ```
2. Connect `@modelcontextprotocol/inspector` to `https://<node>.<tailnet>.ts.net/mcp` (Streamable HTTP).
3. Complete GitHub OAuth 2.1 + PKCE (or reuse your existing session).
4. Confirm **`26` `blender_*` tools** are listed.
5. Call `blender_get_screenshot_of_area_as_image` with:
   ```json
   {
     "area_ui_type": "VIEW_3D",
     "size_limit_in_bytes": 0
   }
   ```
   - **Verified result:** `200 OK` (`11.93 s` gateway / `13.45 s` client), returning the live `VIEW_3D` viewport `image/png` (`1574×999`) intact inside MCP Inspector.
   - **Compression policy:** PNGs under `250 KB` pass through untouched (`gateway_compression_bytes_saved_total 0`); larger screenshots are resized/compressed to JPEG (max `1600px`, quality `80`) only when strictly smaller.

---

## Client Compatibility Note

Your gateway preserves MCP `image` content blocks end-to-end. If screenshots appear stripped or flattened when using **Google Gemini Web App**, that limitation originates in Google's hosted MCP client bridge — see [gemini-web-mcp-limitations.md](gemini-web-mcp-limitations.md).
