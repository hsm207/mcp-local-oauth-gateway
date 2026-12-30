# MicroSandbox MCP Setup (Windows Host + Linux Guest)

This guide adds **MicroSandbox** (`microsandbox-mcp@0.8.7`) as a dedicated connector alongside existing gateways in `mcp-local-oauth-gateway`. It follows the same one-gateway-per-server layout as [Run Multiple MCP Servers](multiple-mcp-servers.md), using host loopback port `9293`, a dedicated Tailscale sidecar (`mcp-microsandbox`), a dedicated GitHub OAuth App, and an isolated state folder (`./runtime/microsandbox`).

> **Before you start:** Follow [Run Multiple MCP Servers](multiple-mcp-servers.md) for the base `gateway-stack` layout, Tailscale Funnel setup, and Docker Compose conventions. Replace `<you>`, `<your-tailnet>`, and `<your-github-login>` with your own values.

---

## 1. Windows `MICROSANDBOX_MCP_HOST_PATHS` Bug & Workaround (`0.8.7`)

In `microsandbox-mcp@0.8.7`, `src/config.ts` splits `MICROSANDBOX_MCP_HOST_PATHS` using `value.split(":")` instead of Node's platform `path.delimiter`. On Windows (`win32 x64`), any drive-letter path such as `C:\Users\<you>\sandbox-clones` is split at `C:`, corrupting the host-path allowlist.

- **Verified workaround:** Omit `MICROSANDBOX_MCP_HOST_PATHS` completely and set `"cwd"` in `configs\microsandbox\mcp.json` to your allowlisted clone directory (for example, `C:\Users\<you>\sandbox-clones`). With `MICROSANDBOX_MCP_HOST_PATH_POLICY=allowlist`, `microsandbox-mcp` allowlists `cwd` without triggering the colon-split bug.
- **Upstream tracking:** Track [`superradcompany/microsandbox-mcp#65`](https://github.com/superradcompany/microsandbox-mcp/pull/65) (currently **OPEN**; live `win32 x64` reproduction posted at [`issuecomment-8210531366`](https://github.com/superradcompany/microsandbox-mcp/pull/65#issuecomment-8210531366)).
- **Upgrade check:** When upgrading beyond `0.8.7`, inspect `dist/config.js` to confirm `path.delimiter` is used before re-enabling `MICROSANDBOX_MCP_HOST_PATHS`.

---

## 2. Prepare a Secret-Free Standalone Clone

Mount only a dedicated, secret-free clone directory into Linux sandboxes—never your primary working tree or a folder containing `.env` files, OAuth secrets, or credentials.

```powershell
mkdir C:\Users\<you>\sandbox-clones
git clone <repo-url> C:\Users\<you>\sandbox-clones\<repo>
cd C:\Users\<you>\sandbox-clones\<repo>
git config core.fileMode false
git config core.autocrlf input
```

Why these two git settings matter on Windows bind mounts:

- **`core.fileMode false`:** Windows NTFS bind mounts expose files as `0755` inside Linux sandboxes; ignoring file mode bits prevents spurious dirty diffs.
- **`core.autocrlf input`:** Keeps LF line endings inside the Linux guest without rewriting files to CRLF.
- **`UV_PROJECT_ENVIRONMENT=/opt/venv`:** Set `UV_PROJECT_ENVIRONMENT=/opt/venv` inside the Linux sandbox environment so `uv` stores its virtual environment on native guest storage instead of the NTFS bind mount.

---

## 3. Configure `configs/microsandbox/mcp.json`, Sidecar, and OAuth App

Add a dedicated `configs\microsandbox` and `runtime\microsandbox` directory under your `gateway-stack` folder.

**`configs\microsandbox\mcp.json`**

```json
{
  "mcpServers": {
    "microsandbox": {
      "command": "C:\\Program Files\\nodejs\\npx.cmd",
      "args": [
        "-y",
        "microsandbox-mcp@0.8.7"
      ],
      "cwd": "C:\\Users\\<you>\\sandbox-clones",
      "env": {
        "MICROSANDBOX_MCP_HOST_PATH_POLICY": "allowlist",
        "MICROSANDBOX_MCP_ENABLE_DANGEROUS": "0"
      },
      "stateful": true
    }
  }
}
```

Key isolation settings:

- **`stateful: true`:** Keeps one `microsandbox-mcp` child process per client session.
- **`MICROSANDBOX_MCP_HOST_PATH_POLICY=allowlist` + `MICROSANDBOX_MCP_ENABLE_DANGEROUS=0`:** Restricts host bind mounts to the allowlisted `cwd` tree and disables dangerous host operations.
- **Dedicated sidecar on port `9293`:** Copy `serve.json` from [Run Multiple MCP Servers](multiple-mcp-servers.md) with `"Proxy": "http://host.docker.internal:9293"`, and add an `mcp-microsandbox` service to `docker-compose.yml` with its own named volume (`mcp-microsandbox-state`).
- **Dedicated GitHub OAuth App:** Create a separate GitHub OAuth App for `https://mcp-microsandbox.<your-tailnet>.ts.net` with callback `https://mcp-microsandbox.<your-tailnet>.ts.net/auth/callback`.
- **Isolated state file:** Point `--state-path` to `.\runtime\microsandbox\state.json` so tokens and keys stay separate from other gateways.

---

## 4. Start the Gateway with Logging (Windows Daemon Caveat)

Redirect both stdout and stderr to `.\runtime\microsandbox\gateway.log` so startup errors, session resets, and upstream exits are preserved:

```powershell
$env:GITHUB_CLIENT_ID = "<MicroSandbox OAuth app client ID>"
$env:GITHUB_CLIENT_SECRET = "<MicroSandbox OAuth app client secret>"
uvx mcp-local-oauth-gateway `
  --public-url https://mcp-microsandbox.<your-tailnet>.ts.net `
  --host 127.0.0.1 --port 9293 `
  --config .\configs\microsandbox\mcp.json `
  --owner <your-github-login> `
  --state-path .\runtime\microsandbox\state.json `
  *> .\runtime\microsandbox\gateway.log
```

> **Windows persistent-daemon tip:** Do not launch the gateway via a non-daemon `subprocess.Popen` from a short-lived script or helper command. On Windows, when the parent job object exits, child processes attached to it are terminated and the Tailscale sidecar immediately returns `502` (`connection refused`). Keep the gateway running in a dedicated persistent terminal, a Windows Scheduled Task, or a detached background service.

---

## 5. Tool-Calling Rules (`stateful: true`)

- **Call MicroSandbox tools sequentially (1 at a time):** Do not emit parallel batches of MicroSandbox tool calls. Concurrent `tools/call` requests against `stateful: true` `microsandbox-mcp@0.8.7` hit `404` / session-terminated races.
- **Prefer blocking `sandbox_exec` (or `sandbox_shell`) over async exec-session polling:** Blocking execution completes within a single tool call and avoids losing in-memory exec session handles across Gemini's tool-execution worker pool. See [Gemini Web App MCP Client Bridge Limitations](gemini-web-mcp-limitations.md) (Sections 5 and 6) for client-side session behavior.
