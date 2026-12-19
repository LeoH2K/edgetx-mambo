# Run the TBS Mambo EdgeTX test suite (tests/mambo).
# usage: .\tools\test.ps1 [-Build] [-- extra pytest args, e.g. -k trims -v]
param(
  [switch]$Build,
  [Parameter(ValueFromRemainingArguments = $true)][string[]]$PytestArgs = @()
)
$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $PSScriptRoot
$Py   = Join-Path $Root 'tools\venv\Scripts\python.exe'

if ($Build) {
  & (Join-Path $PSScriptRoot 'build.ps1') -PcbRev MAMBO
  if ($LASTEXITCODE) { exit $LASTEXITCODE }
}

# test dependencies (no-op when already installed)
& $Py -m pip install -q pytest unicorn pyelftools capstone
if ($LASTEXITCODE) { exit $LASTEXITCODE }

Push-Location (Join-Path $Root 'tests\mambo')
try {
  & $Py -m pytest @PytestArgs
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
