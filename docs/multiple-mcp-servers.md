# Run Multiple MCP Servers

This guide shows how to expose two local MCP servers at the same time: **Blender** and **Chrome Launcher**. You get two gateways, two public HTTPS addresses, and two separate connectors in your AI client.

Here is the whole shape before we build it. One cloud client, two public hostnames, two sidecars, two loopback copies of `mcp-local-oauth-gateway`, and two upstream servers.

```mermaid
%%{init: {"flowchart": {"wrappingWidth": 500}}}%%
flowchart LR
    subgraph Client["Cloud AI client (e.g. Gemini web app)"]
        A1["Connector: Blender"]
        B1["Connector: Local Chrome"]
    end
    subgraph Host["Windows host"]
        subgraph Docker["Docker Desktop sidecars"]
            SA["mcp-blender<br/>Tailscale node"]
            SB["mcp-chrome<br/>Tailscale node"]
        end
        GA["mcp-local-oauth-gateway<br/>Blender gateway<br/>127.0.0.1:9291<br/>config key: blender"]
        GB["mcp-local-oauth-gateway<br/>Chrome gateway<br/>127.0.0.1:9292<br/>config key: chrome"]
        BL["Blender + MCP add-on<br/>127.0.0.1:9876"]
        CH["Chrome + Launcher<br/>DevTools 127.0.0.1:9223"]
        S1["./runtime/blender/state.json"]
        S2["./runtime/chrome/state.json"]
    end
    GH["GitHub OAuth"]
    A1 -->|"HTTPS /mcp"| SA
    B1 -->|"HTTPS /mcp"| SB
    SA -->|"proxy to host loopback"| GA
    SB -->|"proxy to host loopback"| GB
    GA -->|"stdio"| BL
    GB -->|"stdio"| CH
    GA <-->|"OAuth 2.1 + PKCE"| GH
    GB <-->|"OAuth 2.1 + PKCE"| GH
    GA -->|"read and write"| S1
    GB -->|"read and write"| S2
```

The recipe works because each piece has one job.

| Piece | Count | Job |
| --- | --- | --- |
| Upstream MCP server | One per gateway | Runs the tools. Here: Blender and Chrome Launcher. |
| Gateway | One per upstream server | Adds OAuth 2.1 and Streamable HTTP. |
| Tailscale sidecar | One per gateway | Owns one hostname and forwards HTTPS to one gateway port. |
| GitHub OAuth App | One per hostname | Handles GitHub sign-in for one gateway. |
| State folder | One per gateway | Keeps each gateway's encrypted state and key apart. |

A single gateway serves exactly one upstream server. Config loading fails if `mcpServers` has zero entries or more than one. Do not put Blender and Chrome in one config. Run two gateways instead. Each sidecar hostname states what it exposes: `mcp-blender` for Blender, `mcp-chrome` for Chrome. In your cloud AI client, name the two connectors **Blender** and **Local Chrome**.

> **Before you start:** Follow [Tailscale Funnel Setup](tailscale-funnel.md) through Step 3. You need Tailscale installed and signed in, and MagicDNS, HTTPS Certificates, and Funnel enabled for your tailnet. You also need Docker Desktop (with Docker Compose), `uv`, and Node.js. This guide was validated on Windows with Docker Desktop, Tailscale `1.106.6`, and image `tailscale/tailscale:v1.106.6`.

---

## 1. Set Up the Working Folder

Make one folder for this stack. All files below live there. Use a path without spaces when you can.

```powershell
$stack = "$HOME\gateway-stack"
New-Item -ItemType Directory -Force `
  "$stack\configs\blender", "$stack\configs\chrome", "$stack\runtime\blender", "$stack\runtime\chrome"
cd $stack
```

The finished tree looks like this:

```text
gateway-stack/
  docker-compose.yml
  configs/
    blender/
      mcp.json
      serve.json
    chrome/
      mcp.json
      serve.json
  runtime/
    blender/    (the Blender gateway writes its state here)
    chrome/     (the Chrome gateway writes its state here)
```

Keep `runtime\blender` and `runtime\chrome` out of version control. They hold your encrypted tokens and the key that unlocks them.

---

## 2. Write One Config per Server

Each gateway needs its own `mcp.json`. The server key in that file becomes the tool prefix in your AI client: `blender_get_screenshot_of_area_as_image`, `chrome_new_page`.

**`configs\blender\mcp.json`**

```json
{
  "mcpServers": {
    "blender": {
      "command": "C:\\Users\\<you>\\.local\\bin\\uv.exe",
      "args": [
        "--directory",
        "C:\\path\\to\\blender_mcp\\mcp",
        "run",
        "blender-mcp"
      ],
      "stateful": true
    }
  }
}
```

**`configs\chrome\mcp.json`**

```json
{
  "mcpServers": {
    "chrome": {
      "command": "C:\\Program Files\\nodejs\\npx.cmd",
      "args": [
        "-y",
        "mcp-chrome-launcher@latest",
        "--userDataDir=C:\\Users\\<you>\\.chrome-dev-profile",
        "--allowUnrestrictedPaths",
        "--categoryExtensions"
      ],
      "stateful": true
    }
  }
}
```

Four details matter:

- **Use the full `npx.cmd` path** on Windows. A bare `npx` often fails when the gateway starts a child process.
- **Share one Chrome profile** between your desktop Chrome and the launcher. The path must match in both places. Add `--logFile <path>` to the args if you want launcher logs.
- **`stateful: true` keeps one child process per client session.** Blender keeps the connection warm, so later tool calls skip startup. Chrome Launcher keeps its browser session alive.
- **Point the Blender path at your clone** of `blender_mcp`. See [Official Blender Lab MCP Setup](blender-mcp.md) for the add-on side. The Blender add-on must listen on `127.0.0.1:9876` before you call Blender tools.

**Prepare the two upstream servers:**

1. Open Blender and confirm the Blender MCP add-on is enabled and listening.
2. Start Chrome with `--remote-debugging-port=9223 --user-data-dir=C:\Users\<you>\.chrome-dev-profile`, or let the launcher start it on the first tool call. Port `9223` is Launcher v0.1.3's default. Check it with:
   ```powershell
   curl.exe -sS -o NUL -w "%{http_code}" http://127.0.0.1:9223/json/version
   ```
   Expect `200`.

---

## 3. Define Two Tailscale Sidecars

Each sidecar is a small Tailscale node in a container. It joins your tailnet with its own hostname, gets its own HTTPS certificate, and forwards public traffic to one gateway on the host.

Both sidecars use the same image tag, `tailscale/tailscale:v1.106.6`. The tag matches the validation run.

Keep `${TS_CERT_DOMAIN}` in the file. Do not type your domain there. The Tailscale container replaces it on startup with the node's full name, `<TS_HOSTNAME>.<your-tailnet>.ts.net`. Tailscale builds that name from your tailnet's MagicDNS suffix and the node's hostname.

**`configs\blender\serve.json`**

```json
{
  "TCP": {
    "443": {
      "HTTPS": true
    }
  },
  "Web": {
    "${TS_CERT_DOMAIN}:443": {
      "Handlers": {
        "/": {
          "Proxy": "http://host.docker.internal:9291"
        }
      }
    }
  },
  "AllowFunnel": {
    "${TS_CERT_DOMAIN}:443": true
  }
}
```

**`configs\chrome\serve.json`**

The file is the same except for the port. Change `9291` to `9292`:

```json
{
  "TCP": {
    "443": {
      "HTTPS": true
    }
  },
  "Web": {
    "${TS_CERT_DOMAIN}:443": {
      "Handlers": {
        "/": {
          "Proxy": "http://host.docker.internal:9292"
        }
      }
    }
  },
  "AllowFunnel": {
    "${TS_CERT_DOMAIN}:443": true
  }
}
```

Now write **`docker-compose.yml`** in the stack root:

```yaml
services:
  mcp-blender:
    image: tailscale/tailscale:v1.106.6
    container_name: mcp-blender
    hostname: mcp-blender
    restart: "no"
    environment:
      TS_AUTHKEY: ${TS_AUTHKEY:-}
      TS_HOSTNAME: mcp-blender
      TS_STATE_DIR: /var/lib/tailscale
      TS_SERVE_CONFIG: /config/serve.json
      TS_USERSPACE: "true"
      TS_AUTH_ONCE: "true"
      TS_BOOT_TIMEOUT: "30m"
      TS_EXTRA_ARGS: "--timeout=30m"
    volumes:
      - mcp-blender-state:/var/lib/tailscale
      - ./configs/blender:/config:ro

  mcp-chrome:
    image: tailscale/tailscale:v1.106.6
    container_name: mcp-chrome
    hostname: mcp-chrome
    restart: "no"
    environment:
      TS_AUTHKEY: ${TS_AUTHKEY:-}
      TS_HOSTNAME: mcp-chrome
      TS_STATE_DIR: /var/lib/tailscale
      TS_SERVE_CONFIG: /config/serve.json
      TS_USERSPACE: "true"
      TS_AUTH_ONCE: "true"
      TS_BOOT_TIMEOUT: "30m"
      TS_EXTRA_ARGS: "--timeout=30m"
    volumes:
      - mcp-chrome-state:/var/lib/tailscale
      - ./configs/chrome:/config:ro

volumes:
  mcp-blender-state:
  mcp-chrome-state:
```

The proxy target is `host.docker.internal` because Docker Desktop forwards that name to the Windows host's loopback interface. The gateway still binds only to `127.0.0.1`, so it never listens on `0.0.0.0` or on your network card. Only the sidecar, which holds your Tailscale login, accepts public traffic.

`TS_BOOT_TIMEOUT=30m` is not optional. Without it, the container stops after 60 seconds while it waits for you to sign in. `TS_EXTRA_ARGS=--timeout=30m` gives the Tailscale client the same patience.

`TS_AUTHKEY` stays empty for these two nodes. You will sign in through the browser on the first start. A key is useful only for an unattended first join, such as a headless server.

---

## 4. Start the Sidecars and Sign In

Pick one compose project name and keep it. The named volumes belong to that project, and they hold each node's login.

```powershell
docker compose -p mcp-gateways up -d
```

Watch the Blender sidecar's log:

```powershell
docker logs -f mcp-blender
```

The log prints a Tailscale login URL. Open it in your browser, sign in with the same Tailscale account, and approve the machine. On the first Funnel node, Tailscale may also ask you to approve the `funnel` attribute for your tailnet; use the one-click link it prints.

When the login finishes, check the node name:

```powershell
docker exec mcp-blender tailscale status --json
```

The `DNSName` value must be `mcp-blender.<your-tailnet>.ts.net.` (the trailing dot is part of the JSON value). Now do the same for `mcp-chrome`. Its `DNSName` must be `mcp-chrome.<your-tailnet>.ts.net.`.

If a login attempt fails and leaves an offline machine in the Tailscale admin console, delete that old machine before you retry. Otherwise the new login gets a `-1` suffix, such as `mcp-blender-1`, and your URL changes.

Both nodes appear in the Tailscale admin console as separate machines. Their login lives in the named volumes `mcp-gateways_mcp-blender-state` and `mcp-gateways_mcp-chrome-state`. Keep those volumes. A later `docker compose -p mcp-gateways up -d` reuses the login and needs no browser step. `docker compose -p mcp-gateways down -v` deletes the login and the URL mapping.

> **Node keys expire.** By default, Tailscale node keys expire after about 180 days. When that happens, repeat the browser sign-in. To avoid the repeat, select **Disable key expiry** for both machines in the admin console.

---

## 5. Create Two GitHub OAuth Apps

Create two OAuth Apps in GitHub (**Settings → Developer settings → OAuth Apps → New OAuth App**). Use one app per hostname. A shared app would send every callback to one gateway.

| Field | App for Blender | App for Chrome |
| --- | --- | --- |
| Application name | `MCP Gateway (Blender)` (any name) | `MCP Gateway (Chrome)` (any name) |
| Homepage URL | `https://mcp-blender.<your-tailnet>.ts.net` | `https://mcp-chrome.<your-tailnet>.ts.net` |
| Authorization callback URL | `https://mcp-blender.<your-tailnet>.ts.net/auth/callback` | `https://mcp-chrome.<your-tailnet>.ts.net/auth/callback` |

Leave **Enable Device Flow** unchecked. Keep **Expire user access tokens** checked. Generate a client secret for each app. Keep both pairs at hand: the Blender app's pair goes into the Blender window, and the Chrome app's pair goes into the Chrome window.

Use the same GitHub account as `--owner` for both gateways.

---

## 6. Start Both Gateways

Open two PowerShell windows. The Blender window runs the gateway on port `9291`. The Chrome window runs the gateway on port `9292`. Run both commands from the `gateway-stack` folder. They use `uvx`, which fetches the latest published gateway (`0.3.1` or later). If you work from a repo clone, use `uv run mcp-local-oauth-gateway` instead.

**Blender window**

```powershell
$env:GITHUB_CLIENT_ID = "<Blender OAuth app client ID>"
$env:GITHUB_CLIENT_SECRET = "<Blender OAuth app client secret>"
uvx mcp-local-oauth-gateway `
  --public-url https://mcp-blender.<your-tailnet>.ts.net `
  --host 127.0.0.1 --port 9291 `
  --config .\configs\blender\mcp.json `
  --owner <your-github-login> `
  --state-path .\runtime\blender\state.json
```

**Chrome window**

```powershell
$env:GITHUB_CLIENT_ID = "<Chrome OAuth app client ID>"
$env:GITHUB_CLIENT_SECRET = "<Chrome OAuth app client secret>"
uvx mcp-local-oauth-gateway `
  --public-url https://mcp-chrome.<your-tailnet>.ts.net `
  --host 127.0.0.1 --port 9292 `
  --config .\configs\chrome\mcp.json `
  --owner <your-github-login> `
  --state-path .\runtime\chrome\state.json
```

Each PowerShell window keeps its `$env:GITHUB_CLIENT_ID` and `$env:GITHUB_CLIENT_SECRET` values until you close it. Open a fresh window for the Chrome gateway. Do not reuse the Blender window's terminal, or the second gateway will try to use the Blender app's credentials.

Each flag has a reason:

- **Different `--port` values.** Each gateway binds its own loopback port.
- **Different `--public-url` values.** Each gateway tells clients its own issuer and OAuth endpoints.
- **Different `--state-path` values.** Each gateway creates its own `state.json` and `state.json.key`. Never point two gateways at the same file, and do not set `LOCAL_MCP_GATEWAY_KEY`; let each gateway generate its own key.
- **Add `--expose-image-urls` to the Blender window** if your AI client strips inline images but can fetch URLs. See [Gemini Web App MCP Client Bridge Limitations](gemini-web-mcp-limitations.md).

Leave both windows open while you use the connectors.

---

## 7. Check the Public Surface

Ask each hostname for its discovery document, the JSON file that tells clients where to sign in. Each document must point to its own host.

```powershell
curl.exe -sS https://mcp-blender.<your-tailnet>.ts.net/.well-known/oauth-authorization-server
curl.exe -sS https://mcp-chrome.<your-tailnet>.ts.net/.well-known/oauth-authorization-server
```

In each response, `issuer`, `authorization_endpoint`, `token_endpoint`, and `registration_endpoint` must start with the matching hostname. If the Blender host answers with the Chrome host's URLs, the sidecars are wired to the wrong ports.

Next, check that both gateways reject unauthenticated calls:

```powershell
curl.exe -sS -i -X POST https://mcp-blender.<your-tailnet>.ts.net/mcp -H "Content-Type: application/json" -d "{}"
curl.exe -sS -i -X POST https://mcp-chrome.<your-tailnet>.ts.net/mcp -H "Content-Type: application/json" -d "{}"
```

Expect a `401` status line (`HTTP/2 401` or `HTTP/1.1 401 Unauthorized`; Tailscale may pick either version). The `-i` flag makes `curl.exe` print the status line and headers along with the body.

Then check health. The backend label is the server key from the active config.

```powershell
curl.exe -sS https://mcp-blender.<your-tailnet>.ts.net/healthz
curl.exe -sS https://mcp-chrome.<your-tailnet>.ts.net/healthz
```

Expect `{"status":"ok",...}` on both, with `blender` in the first response and `chrome` in the second. A Chrome probe normally takes 4 to 9 seconds on Windows because `npx -y mcp-chrome-launcher@latest` spawns `npx chrome-devtools-mcp` on each `/healthz` check. Current builds use a 30-second readiness timeout (raised from 10 seconds in `0.3.1` and 5 seconds in `0.3.0`) so warm-cache cold starts do not cause false-negative `503` responses; exceeding 30 seconds indicates a stalled registry/network or a hung subprocess.

Finally, confirm that both gateways wrote state:

```powershell
Get-ChildItem .\runtime\blender, .\runtime\chrome | Select-Object FullName, Length
```

Each folder has a `state.json` and a `state.json.key`. The four files are not copies of one another.

---

## 8. Connect Both Connectors

Use MCP Inspector for the first run, or add the connectors straight to your AI client. In your client, name them **Blender** and **Local Chrome**. The steps are the same for each server.

In **MCP Inspector** (version `2.20.0` or later), choose **Add Servers → + Add manually**. Set **Transport** to `streamable-http`, enter the URL, and click **Add**.

1. Add `https://mcp-blender.<your-tailnet>.ts.net/mcp`. Connect. Sign in to GitHub as your owner account. Approve the consent screen.
2. Open **Tools**. You should see `26` tools, all starting with `blender_`. Call `blender_get_blendfile_summary_datablocks` with `{}`. It returns data from your open Blender scene.
3. In a second Inspector tab or window, add `https://mcp-chrome.<your-tailnet>.ts.net/mcp`. Connect. Sign in again as the owner.
4. Open **Tools**. Every name starts with `chrome_`, and none starts with `blender_`.
5. Call `chrome_new_page` with:
   ```json
   {"url": "data:text/html,<h1>GATEWAY_CHROME_PROFILE_MARKER</h1>"}
   ```
   Then call `chrome_evaluate_script` with the returned page id and `function` set to `() => document.body.innerText`. The result contains `GATEWAY_CHROME_PROFILE_MARKER`, and the tab appears in your shared Chrome profile.

Both sessions now run at the same time. Stop the Blender gateway with `Ctrl+C` in the Blender window. The Chrome call still works. The Blender host returns `502` until you start the Blender gateway again. After a restart, reconnect in your client and initialize a new session before you call tools; `stateful: true` closed the old upstream child when the gateway stopped.

Signing in on the Blender host sets cookies for that host only. The Chrome host asks for its own sign-in on the first connection. That is expected: each hostname is its own OAuth issuer.

---

## 9. Stop the Stack

Stop the gateways with `Ctrl+C` in each window. Stop the sidecars from the stack folder:

```powershell
docker compose -p mcp-gateways stop
```

Then check that the ports are free and no sidecar is up:

```powershell
Get-NetTCPConnection -LocalPort 9291,9292 -State Listen -ErrorAction SilentlyContinue
docker ps --filter name=mcp- --format "{{.Names}}"
```

Both commands should print nothing. Stopping the containers also stops their Funnel listeners.

Use `stop`, not `down -v`. `stop` keeps the named volumes, so the next `up -d` needs no login and keeps the same hostnames. The shared Chrome on port `9223` stays running if you started it yourself.

---

## Troubleshooting

**The Blender host shows Chrome's tools.** Check `serve.json` ports. The Blender sidecar must proxy to `9291` and the Chrome sidecar to `9292`. Then recreate the sidecar that is wrong. The command below recreates `mcp-blender`; use `mcp-chrome` if the Chrome sidecar is the wrong one:

```powershell
docker compose -p mcp-gateways up -d --force-recreate mcp-blender
```

**A sidecar exits during first login.** Confirm `TS_BOOT_TIMEOUT=30m` and `TS_EXTRA_ARGS=--timeout=30m` are in `docker-compose.yml`. Without them, the container gives up after 60 seconds.

**The hostname gained a `-1` suffix.** The login was lost or an old offline node still holds the name. Delete the old machine in the Tailscale admin console. Then reset only the affected node. The commands below use `mcp-blender`; replace it with `mcp-chrome` if the Chrome node collided:

```powershell
docker compose -p mcp-gateways rm -sf mcp-blender
docker volume rm mcp-gateways_mcp-blender-state
docker compose -p mcp-gateways up -d mcp-blender
docker logs -f mcp-blender
```

The `rm -sf` command stops and removes only the Blender container. Docker then lets you remove its volume, because no container refers to it any more. Sign in again when the log prints the login URL. To reset both nodes at once, use `docker compose -p mcp-gateways down -v`; it deletes both named volumes, so both nodes need a fresh login.

**Chrome `/healthz` returns `503`.** Check the gateway version. Current builds use a 30-second probe timeout (raised from 10 seconds in `0.3.1` and 5 seconds in `0.3.0`) to cover Windows cold starts of `npx -y mcp-chrome-launcher@latest` → `npx chrome-devtools-mcp` (~9 seconds with a warm cache). If it still times out past 30 seconds, suspect a stalled npm registry/network or a hung subprocess. Tools work even when the probe times out.

**A tool call fails with `Session not found` after a restart.** Reconnect the client so it initializes a new session. With `stateful: true`, a gateway restart closes the server process that held the session.

**Chrome opens with the wrong profile.** The launcher attaches to port `9223` and passes your `--userDataDir`. Make sure the path in `configs\chrome\mcp.json` matches the profile you use, and close any other Chrome that opened that folder without the debug port.

**You want a third connector later.** Repeat this guide for one new server: add a config key, a hostname, a port, a state folder, and a GitHub OAuth app. Nothing in the existing two gateways needs to change. For a complete third-connector walkthrough on port `9293` (including Windows allowlist workarounds), see [MicroSandbox MCP Setup](microsandbox-mcp.md).
