$ErrorActionPreference = "Stop"
$stamp = Get-Date -Format "yyyyMMdd-HHmmss"
$dest = Join-Path $PSScriptRoot "..\backups\$stamp"
New-Item -ItemType Directory -Force -Path $dest | Out-Null
docker compose exec -T pokemon-market sh -c "tar czf - /data" | Set-Content -Encoding Byte (Join-Path $dest "pokemon-card-intelligence-data.tar.gz")
Write-Host "Backup written to $dest"
