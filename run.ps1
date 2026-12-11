# PowerShell 7. A separate short-lived Compose project for each benchmark.
$ErrorActionPreference = "Stop"
$project = "invoice-lab-" + [Guid]::NewGuid().ToString("N").Substring(0,10)
$priorPassword = $env:LAB_PASSWORD
$env:LAB_PASSWORD = [Guid]::NewGuid().ToString("N")
Push-Location -LiteralPath $PSScriptRoot
try {
    New-Item -ItemType Directory -Path "out" -Force | Out-Null
    docker compose -p $project up --build --wait --wait-timeout 220 -d
    if ($LASTEXITCODE -ne 0) { throw "Docker Compose was not ready." }
    docker compose -p $project exec -T api python benchmark.py
    if ($LASTEXITCODE -ne 0) { throw "Benchmark failed." }
    docker compose -p $project exec -T api python integration_demo.py
    if ($LASTEXITCODE -ne 0) { throw "Integration replay failed." }
    Write-Host "Report: $PSScriptRoot\out\index.html"
} catch {
    docker compose -p $project logs --tail 16 n8n api
    throw
} finally {
    docker compose -p $project down -v
    $env:LAB_PASSWORD = $priorPassword
    Pop-Location
}
