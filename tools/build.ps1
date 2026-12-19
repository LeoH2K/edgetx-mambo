# Build an EdgeTX firmware with the portable toolchain in this folder.
# usage: .\tools\build.ps1 [-Pcb X7] [-PcbRev MAMBO] [-Clean] [-Target firmware] [-Extra @('-DDEBUG=YES')]
param(
  [string]$Pcb = 'X7',
  [string]$PcbRev = 'MAMBO',
  [string]$Target = 'firmware',
  [switch]$Clean,
  [string[]]$Extra = @()
)
$ErrorActionPreference = 'Stop'
$Root  = Split-Path -Parent $PSScriptRoot
$Tools = Join-Path $Root 'tools'
$Src   = Join-Path $Root 'edgetx'
$Build = Join-Path $Root ("build\" + $PcbRev.ToLower())

$env:PATH = "$Tools\venv\Scripts;$Tools\bin;$env:PATH"
if ($Clean -and (Test-Path $Build)) { Remove-Item -Recurse -Force $Build }

# Configure the ARM build directly (skips the host-compiler superbuild).
cmake -S $Src -B $Build -G Ninja -Wno-dev `
  -DCMAKE_TOOLCHAIN_FILE="$Src/cmake/toolchain/arm-none-eabi.cmake" `
  -DARM_TOOLCHAIN_DIR="$Tools/bin" `
  -DPython3_EXECUTABLE="$Tools/venv/Scripts/python.exe" `
  -DEdgeTX_SUPERBUILD=0 -DNATIVE_BUILD=0 `
  -DCMAKE_BUILD_TYPE=Release `
  -DPCB="$Pcb" -DPCBREV="$PcbRev" `
  @Extra
if ($LASTEXITCODE) { exit $LASTEXITCODE }

cmake --build $Build --target $Target
exit $LASTEXITCODE
