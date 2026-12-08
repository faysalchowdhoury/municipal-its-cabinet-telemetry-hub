param([ValidateSet("run", "test", "refresh", "setup")][string]$Task = "run")

$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot
$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    if (Get-Command py -ErrorAction SilentlyContinue) { py -3 -m venv .venv }
    else { python -m venv .venv }
    if (-not (Test-Path $python)) { throw "Could not create .venv. Install Python 3.10+ from python.org." }
    $Install = $true
}
if ($Install -or $Task -eq "setup") {
    & $python -m pip install -q -r requirements.txt
    if ($LASTEXITCODE -ne 0) { throw "pip install failed" }
}

switch ($Task) {
    "run"     { & $python -m streamlit run app/dashboard.py }
    "test"    { & $python -m pytest -q }
    "refresh" { & $python -m src.data_sources }
}
exit $LASTEXITCODE
