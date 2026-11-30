# Быстрый старт на Windows: .\scripts\setup.ps1  (из папки amelia)
# Telegram-дополнение: .\scripts\setup.ps1 -Telegram
param([switch]$Telegram)
$ErrorActionPreference = "Stop"

python -m venv .venv
$extras = if ($Telegram) { "dev,telegram" } else { "dev" }
& .\.venv\Scripts\python.exe -m pip install -q -e ".[$extras]"
if (-not (Test-Path .env)) { Copy-Item .env.example .env }

Write-Host "Готово. Ollama: https://ollama.com/download, затем: ollama pull qwen2.5:7b; ollama pull bge-m3"
Write-Host "Запуск: .\.venv\Scripts\python.exe -m amelia cli   (или telegram)"
