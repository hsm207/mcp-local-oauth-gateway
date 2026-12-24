# Tailscale Funnel Setup (Windows)

Step-by-step guide for exposing `mcp-local-oauth-gateway` over a free, static HTTPS URL using **Tailscale Funnel** — no custom domain and no 40 req/min rate cap.

> **Security invariant:** The gateway binds strictly to loopback (`127.0.0.1:9191`). Tailscale Funnel acts purely as an encrypted ingress pipe forwarding public HTTPS traffic on port `443` to `127.0.0.1:9191`. Run both only during active sessions.

> **More than one server?** One gateway serves one upstream MCP server. To run Blender and Chrome Launcher at the same time, use the container sidecar recipe in [Run Multiple MCP Servers](multiple-mcp-servers.md).

---

## Validation Status

| Step | Description | Status |
| --- | --- | --- |
| 1 | Install Tailscale via `winget` | Verified (`1.106.6`) |
| 2 | Sign in to Tailscale | Verified |
| 3 | Enable MagicDNS, HTTPS certs, and Funnel in admin console | Verified |
| 4 | Start Funnel forwarding `443` → `127.0.0.1:9191` | Verified |
| 5 | Run gateway with `--public-url` + GitHub OAuth App | Verified (`/.well-known` 200, unauth `/mcp` 401 over HTTPS) |
| 6 | Smoke-test with `@modelcontextprotocol/inspector` | Verified (23 `everything_*` tools, `everything_echo` → `Echo: ok`) |

---

## Step 1: Install Tailscale via `winget` (Verified)

```powershell
winget install --id Tailscale.Tailscale -e --accept-package-agreements --accept-source-agreements
```

Verified output:
- Installed `Tailscale.Tailscale` **`1.106.6`** (requires approving the Windows UAC prompt).
- Binary path: `C:\Program Files\Tailscale\tailscale.exe`.

> **Windows gotcha:** An already-open terminal won't see `tailscale` on `PATH` immediately after `winget` finishes. Either open a new PowerShell window or call `& "C:\Program Files\Tailscale\tailscale.exe"` directly.

Verify the install and check sign-in status:

```powershell
& "C:\Program Files\Tailscale\tailscale.exe" version
& "C:\Program Files\Tailscale\tailscale.exe" status
```

---

## Step 2: Sign in to Tailscale (Verified)

Either sign in from the Tailscale system-tray icon or open the login URL printed by `tailscale status` (or `tailscale up`).

Verify the node is connected and inspect its MagicDNS hostname and HTTPS cert status:

```powershell
$ts = "C:\Program Files\Tailscale\tailscale.exe"
& $ts status
$j = & $ts status --json | ConvertFrom-Json
"DNSName=$($j.Self.DNSName)"
"MagicDNSSuffix=$($j.MagicDNSSuffix)"
"CertDomains=$($j.CertDomains -join ',')"
```

What to expect right after a fresh login:
- `MagicDNSSuffix` is already populated with your randomized tailnet domain (`tailXXXXXX.ts.net`), so your static URL will be `https://<node>.<tailnet>.ts.net`.
- `CertDomains=` is empty until **HTTPS Certificates** are enabled in Step 3.

---

## Step 3: Enable MagicDNS, HTTPS Certificates, and Funnel

1. **(Optional, recommended for privacy)** In the Tailscale admin console → **Machines**, rename your device to something generic (e.g. `my-gateway`), because Let's Encrypt certificates are logged in public Certificate Transparency logs.
2. Go to **DNS** → confirm **MagicDNS** is on → click **Enable HTTPS** under *HTTPS Certificates*.
3. Funnel requires the `funnel` attribute in your tailnet ACLs (Tailscale prompts you automatically with a one-click link the first time you run `tailscale funnel 9191`, or you can enable it under **Access controls**).

Once MagicDNS and HTTPS are enabled, re-running the check shows `CertDomains=<node>.<tailnet>.ts.net` (matching `DNSName` without the trailing dot).

---

## Step 4: Enable & Start Tailscale Funnel

Forward public HTTPS (`:443`) to the gateway's loopback port (`127.0.0.1:9191`):

- **Foreground (auto-stops on `Ctrl+C`, recommended for on-demand sessions):**
  ```powershell
  & "C:\Program Files\Tailscale\tailscale.exe" funnel 9191
  ```
- **Background (persists across terminal windows until reset):**
  ```powershell
  & "C:\Program Files\Tailscale\tailscale.exe" funnel --bg 9191
  & "C:\Program Files\Tailscale\tailscale.exe" funnel status
  ```

The first time you run this on a fresh tailnet, Tailscale prints a one-click approval URL (`https://login.tailscale.com/f/funnel?node=<id>`) to add the `funnel` attribute to your ACL policy, and waits until you approve it in the browser.

To tear down Funnel when you step away:

```powershell
# Disable just the HTTPS:443 proxy (printed by Tailscale after --bg start)
& "C:\Program Files\Tailscale\tailscale.exe" funnel --https=443 off

# Or clear the entire serve/funnel config
& "C:\Program Files\Tailscale\tailscale.exe" funnel reset
```

Verified output when started:

```text
Available on the internet:

https://<node>.<tailnet>.ts.net/
|-- proxy http://127.0.0.1:9191

Funnel started and running in the background.
To disable the proxy, run: tailscale funnel --https=443 off
```

---

## Step 5: Configure a GitHub OAuth App & Run the Gateway (Verified)

1. Go to GitHub → **Settings** → **Developer settings** → **OAuth Apps** → **New OAuth App**:
   - **Homepage URL:** `https://<node>.<tailnet>.ts.net`
   - **Redirect URI:** `https://<node>.<tailnet>.ts.net/auth/callback`
   - Keep **Allow wildcard matching** and **Enable Device Flow** unchecked; keep **Expire user access tokens** checked (for rotating refresh tokens).
2. Generate a Client Secret.
3. Copy `.env.example` to `.env` (gitignored) and fill in `GITHUB_CLIENT_ID`, `GITHUB_CLIENT_SECRET`, `PUBLIC_URL`, `GATEWAY_CONFIG`, and `GATEWAY_OWNER`.
   - **Windows gotcha:** In `mcp.json`, use the full `npx.cmd` path (e.g. `C:\Program Files\nodejs\npx.cmd`) rather than bare `npx`.
4. Launch the gateway with the helper script:

```bash
uv run python scripts/start_gateway.py
```

5. Verify public HTTPS discovery and the unauthenticated `401` gate:

```powershell
curl https://<node>.<tailnet>.ts.net/.well-known/oauth-authorization-server
# Expect 200 JSON with issuer/authorization/token/registration pointing to https://<node>.<tailnet>.ts.net

curl -X POST https://<node>.<tailnet>.ts.net/mcp -H "Content-Type: application/json" -d "{}"
# Expect 401 Unauthorized (Bearer error="invalid_token")
```

---

## Step 6: Smoke-Test with MCP Inspector

Run `@modelcontextprotocol/inspector` pointed at `https://<node>.<tailnet>.ts.net/mcp`:

```powershell
npx @modelcontextprotocol/inspector
```

In the browser UI:
- **Transport Type:** `Streamable HTTP`
- **URL:** `https://<node>.<tailnet>.ts.net/mcp`
- Click **Connect** → complete GitHub OAuth 2.1 + PKCE in your browser → list tools and run `everything_echo`.

*Also note the warning printed by FastMCP when running locally:* `Authorization consent screen disabled` — expected for the local single-owner dev setup; keep `tailscale funnel --https=443 off` when stepping away.

### Live Verification Notes
- **Public CT-log scanners:** Because Let's Encrypt certificates for `<node>.<tailnet>.ts.net` are published to Certificate Transparency logs, automated scanners may probe paths such as `GET /.env` or `GET /.git/HEAD` within minutes of Funnel starting. The gateway serves `404 Not Found` for all unknown paths; keep Funnel off when not actively testing.
- **Live image passthrough (Blender Lab MCP):** Reconnecting MCP Inspector to the same HTTPS Funnel URL backed by [blender-mcp.md](blender-mcp.md) reused the existing OAuth session, discovered all `26` `blender_*` tools, and returned `blender_get_screenshot_of_area_as_image` (`image/png`, `1574×999`) intact with zero compression loss when under the `250 KB` threshold.

---

## Step 7: Turning Funnel Off (Security Caveat)

Stopping `mcp-local-oauth-gateway` does **not** stop Tailscale Funnel. Funnel runs separately inside the Tailscale service.

- While nothing listens on port `9191`, visitors get `502 Bad Gateway`.
- If you leave Funnel enabled and later start *another* local app or dev server on port `9191`, Tailscale immediately exposes that app to the public internet with no OAuth in front of it.

Check and disable Funnel from the CLI when you are done:

```powershell
# Check what Funnel is currently exposing
tailscale funnel status

# Turn off Funnel on port 443
tailscale funnel --https=443 off
```

*(On Windows, the Tailscale tray app does not have a per-port Funnel toggle. You can either run the CLI command above, disconnect Tailscale entirely from the tray menu, or disable Funnel globally for the node in the Tailscale Admin Console.)*

When you turn Funnel back on later, your node keeps the same static URL (`https://<node>.<tailnet>.ts.net`). Nothing needs to be reconfigured in GitHub OAuth or your AI client.
