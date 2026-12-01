[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)][string]$Python,
    [Parameter(Mandatory=$true)][string]$RunId
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $projectRoot
try {
    & $Python -B 'scripts\build_release.py' --run-id $RunId
    if ($LASTEXITCODE -ne 0) { throw "Private build failed ($LASTEXITCODE)." }
} finally {
    Pop-Location
}
