# Gets a 1-hour OAuth access token for sp-mcp-reader and puts it in $env:DBX_MCP_TOKEN (STEG6-PLAN.md section 6).
#
# Dot-source it, so the variable stays in your shell, and start Claude Code from the same shell:
#     . ./mcp/get-token.ps1
#     claude
#
# Reads mcp/.env (gitignored, see mcp/.env.example). Works in Windows PowerShell 5.1 and PowerShell 7.
# The token is never printed or written to disk. When it expires, MCP calls fail with 401: run this again
# and restart Claude Code.

$envFile = Join-Path $PSScriptRoot ".env"
if (-not (Test-Path $envFile)) { throw "Missing $envFile. Copy mcp/.env.example and fill it in." }

$cfg = @{}
Get-Content $envFile | Where-Object { $_ -match '^\s*[A-Z_]+=' } | ForEach-Object {
    $k, $v = $_ -split '=', 2
    $cfg[$k.Trim()] = $v.Trim()
}

$basic = [Convert]::ToBase64String([Text.Encoding]::ASCII.GetBytes(
        "$($cfg.MCP_READER_CLIENT_ID):$($cfg.MCP_READER_CLIENT_SECRET)"))

# Only the scopes the two MCP servers need: sql (Databricks SQL MCP) and genie (Genie MCP). Not all-apis.
$resp = Invoke-RestMethod -Method Post -Uri "$($cfg.DATABRICKS_HOST)/oidc/v1/token" `
    -Headers @{ Authorization = "Basic $basic" } `
    -ContentType "application/x-www-form-urlencoded" `
    -Body "grant_type=client_credentials&scope=sql%20genie"

$env:DBX_MCP_TOKEN = $resp.access_token
$env:DATABRICKS_HOST = $cfg.DATABRICKS_HOST
$env:GENIE_SPACE_ID = $cfg.GENIE_SPACE_ID
Write-Host ("DBX_MCP_TOKEN set for sp-mcp-reader, scope '{0}', valid {1} min." -f $resp.scope, [int]($resp.expires_in / 60))
