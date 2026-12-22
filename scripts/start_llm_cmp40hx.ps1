<#
.SYNOPSIS
  Запуск локальной LLM (google/gemma-4-12b-qat на NVIDIA CMP 40HX, порт 1234) через оркестратор NightRig.
  Использует готовый пресет `cdio-monitor` (--cache-ram 0 --no-cache-idle-slots, CUDA12, watchdog).

.EXAMPLE
  .\scripts\start_llm_cmp40hx.ps1
  .\scripts\start_llm_cmp40hx.ps1 -Stop
#>
param(
    [string]$SlopDir = $env:NIGHTRIG_DIR,
    [string]$PresetId = "cdio-monitor",
    [int]$NightRigPort = 8787,
    [int]$LlmPort = 1234,
    [switch]$Stop
)

$ErrorActionPreference = "Stop"
$baseUrl = "http://127.0.0.1:$NightRigPort"

function Test-HttpOk([string]$Url, [int]$TimeoutSec = 2) {
    try {
        $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec $TimeoutSec -ErrorAction Stop
        return ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 300)
    } catch {
        return $false
    }
}

if ($Stop) {
    if (Test-HttpOk "$baseUrl/api/servers") {
        Write-Host "Останавливаю слоты LLM через NightRig ($baseUrl)..." -ForegroundColor Yellow
        Invoke-RestMethod -Method Post -Uri "$baseUrl/api/servers/stop-all" -TimeoutSec 10 -ErrorAction SilentlyContinue | Out-Null
    }
    Write-Host "Готово." -ForegroundColor Green
    exit 0
}

if (-not $SlopDir -or -not (Test-Path $SlopDir)) {
    throw "Не задана или не найдена папка NightRig (передайте -SlopDir или задайте переменную среды NIGHTRIG_DIR): $SlopDir"
}

# Выгружаем LM Studio server, если он держит порт 1234
$lms = Join-Path $env:USERPROFILE ".lmstudio\bin\lms.exe"
if ((Test-Path $lms) -and -not (Test-HttpOk "$baseUrl/api/system")) {
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & $lms server stop *>$null
    & $lms unload --all *>$null
    $ErrorActionPreference = $oldEap
}

if (-not (Test-HttpOk "$baseUrl/api/system")) {
    Write-Host "[1/3] Запускаю демон NightRig из $SlopDir на порту $NightRigPort..." -ForegroundColor Cyan
    $uvExe = Join-Path $env:USERPROFILE ".local\bin\uv.exe"
    if (-not (Test-Path $uvExe)) { $uvExe = "uv" }
    Start-Process -FilePath $uvExe -ArgumentList @("run", "nightrig", "--headless", "--host", "127.0.0.1", "--port", "$NightRigPort") -WorkingDirectory $SlopDir -WindowStyle Hidden | Out-Null
    $ready = $false
    for ($i = 0; $i -lt 30; $i++) {
        Start-Sleep -Milliseconds 500
        if (Test-HttpOk "$baseUrl/api/system") {
            $ready = $true
            break
        }
    }
    if (-not $ready) {
        throw "NightRig не поднялся на $baseUrl за 15 секунд."
    }
}

Write-Host "[2/3] Запускаю пресет '$PresetId' (Gemma 4 12B QAT на NVIDIA CMP 40HX)..." -ForegroundColor Cyan
$res = Invoke-RestMethod -Method Post -Uri "$baseUrl/api/servers/start-preset/$PresetId" -TimeoutSec 120

Write-Host "[3/3] Проверяю готовность http://127.0.0.1:$LlmPort/health ..." -ForegroundColor Cyan
$healthy = $false
for ($i = 0; $i -lt 60; $i++) {
    if (Test-HttpOk "http://127.0.0.1:$LlmPort/health") {
        $healthy = $true
        break
    }
    Start-Sleep -Seconds 1
}
if (-not $healthy) {
    throw "Сервер LLM на порту $LlmPort не вышел в online. Проверьте логи в $SlopDir\logs"
}

Write-Host "LLM сервер готов: http://127.0.0.1:$LlmPort/v1 (алиас google/gemma-4-12b-qat)" -ForegroundColor Green
$res.running | ConvertTo-Json -Depth 4
