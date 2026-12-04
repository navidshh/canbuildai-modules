$ErrorActionPreference = "Stop"
$moduleRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $moduleRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    py -3.12 -m venv .venv
    .venv\Scripts\python.exe -m pip install --upgrade pip
    .venv\Scripts\python.exe -m pip install -r requirements.txt
}

# EnergyPlus: use OSM_ENERGYPLUS_EXE if set, else look for a local OpenStudio / EnergyPlus install.
if (-not $env:OSM_ENERGYPLUS_EXE) {
    $candidates = @(Get-ChildItem "C:\openstudio*\EnergyPlus\energyplus.exe", "C:\EnergyPlusV*\energyplus.exe" -ErrorAction SilentlyContinue |
        Sort-Object FullName -Descending)
    if ($candidates) { $env:OSM_ENERGYPLUS_EXE = $candidates[0].FullName }
}
if ($env:OSM_ENERGYPLUS_EXE) { Write-Host "EnergyPlus: $env:OSM_ENERGYPLUS_EXE" } else { Write-Warning "EnergyPlus not found; simulations disabled." }

.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8010
