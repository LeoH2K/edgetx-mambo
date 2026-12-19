# Run the web flasher tests (tests/web, Node built-in test runner).
# usage: .\tools\test-web.ps1
# The protocol tests use tools\venv (unicorn) and the stock FIRMWARE.BIN in the
# project root; without them they are skipped.
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
Push-Location $Root
try {
  & node --test 'tests/web/*.test.mjs'
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
