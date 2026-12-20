param(
    [string]$EnvFile = (Join-Path $PSScriptRoot "..\.env")
)

$ErrorActionPreference = "Stop"

$resolvedEnv = Resolve-Path -LiteralPath $EnvFile -ErrorAction SilentlyContinue
if (-not $resolvedEnv) {
    throw "Missing env file at '$EnvFile'. Copy .env.example to .env and fill in your values."
}

foreach ($rawLine in Get-Content -LiteralPath $resolvedEnv) {
    $line = $rawLine.Trim()
    if (-not $line -or $line.StartsWith("#")) { continue }
    $idx = $line.IndexOf("=")
    if ($idx -lt 1) { continue }
    $key = $line.Substring(0, $idx).Trim()
    $val = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
    if ($val) {
        [Environment]::SetEnvironmentVariable($key, $val, "Process")
    }
}

$required = @("GITHUB_CLIENT_ID", "GITHUB_CLIENT_SECRET", "PUBLIC_URL", "GATEWAY_CONFIG", "GATEWAY_OWNER")
foreach ($name in $required) {
    if (-not [Environment]::GetEnvironmentVariable($name, "Process")) {
        throw "Required variable '$name' is missing or empty in '$resolvedEnv'."
    }
}

$gatewayHost = if ($env:GATEWAY_HOST) { $env:GATEWAY_HOST } else { "127.0.0.1" }
$gatewayPort = if ($env:GATEWAY_PORT) { $env:GATEWAY_PORT } else { "9191" }
$repoRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$exe = Join-Path $repoRoot ".venv\Scripts\local-mcp-gateway.exe"

if (-not (Test-Path -LiteralPath $exe)) {
    throw "Gateway executable not found at '$exe'. Run: uv pip install --python .venv/Scripts/python.exe -e '.[dev]'"
}

$gatewayArgs = @(
    "--public-url", $env:PUBLIC_URL,
    "--host", $gatewayHost,
    "--port", $gatewayPort,
    "--config", $env:GATEWAY_CONFIG,
    "--owner", $env:GATEWAY_OWNER
)
if ($env:EXPOSE_IMAGE_URLS -match '^(1|true|yes)$') {
    $gatewayArgs += "--expose-image-urls"
}

& $exe @gatewayArgs
