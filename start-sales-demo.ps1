[CmdletBinding()]
param([switch]$PrepareOnly, [switch]$Check)
$ErrorActionPreference = "Stop"
Push-Location $PSScriptRoot
try {
    $python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path -LiteralPath $python)) {
        if (Get-Command py -ErrorAction SilentlyContinue) { & py -3 -m venv .venv }
        else { & python -m venv .venv }
        if ($LASTEXITCODE -ne 0) { throw "Python virtual environment setup failed." }
    }
    & $python -c "import alembic, defusedxml, fastapi, openai, openpyxl, pdfplumber, PIL, sqlalchemy, uvicorn" 2>$null
    if ($LASTEXITCODE -ne 0) {
        & $python -m pip install -r requirements.txt
        if ($LASTEXITCODE -ne 0) { throw "Backend dependency setup failed." }
    }
    if (!$PrepareOnly -and !(Test-Path -LiteralPath "frontend\node_modules\next\dist\bin\next")) {
        Push-Location frontend
        try {
            & npm.cmd ci --no-audit --no-fund
            if ($LASTEXITCODE -ne 0) { throw "Frontend dependency setup failed." }
        } finally { Pop-Location }
    }
    if ($PrepareOnly) { & $python -m database.sales_demo }
    elseif ($Check) { & $python -m app.sales_demo_launcher --check }
    else { & $python -m app.sales_demo_launcher }
    if ($LASTEXITCODE -ne 0) { throw "Sales demo did not start. See the error above." }
} finally { Pop-Location }
