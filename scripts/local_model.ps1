[CmdletBinding()]
param(
    [ValidateSet('start', 'status', 'stop')]
    [string]$Action = 'status',
    [string]$Config = (Join-Path $PSScriptRoot '..\local_model.json')
)

$ErrorActionPreference = 'Stop'
$settings = Get-Content -LiteralPath $Config -Raw | ConvertFrom-Json
$stateDirectory = [System.IO.Path]::GetFullPath($settings.state_directory)
$receiptPath = Join-Path $stateDirectory 'process.json'
$endpoint = "http://127.0.0.1:$($settings.port)"

function Get-OwnedProcess {
    if (-not (Test-Path -LiteralPath $receiptPath)) { return $null }
    $receipt = Get-Content -LiteralPath $receiptPath -Raw | ConvertFrom-Json
    $processInfo = Get-CimInstance Win32_Process -Filter "ProcessId = $($receipt.pid)"
    if (-not $processInfo) { return $null }
    if ($processInfo.ExecutablePath -ne $settings.server_executable -or
        -not $processInfo.CommandLine.Contains($settings.model_file) -or
        -not $processInfo.CommandLine.Contains($settings.model)) {
        throw 'Saved PID does not match this model server; inspect process.json before stopping it.'
    }
    return Get-Process -Id $receipt.pid
}

function Test-ModelReady {
    try {
        $health = Invoke-RestMethod -Uri "$endpoint/health" -NoProxy -TimeoutSec 2
        if ($health.status -ne 'ok') { return $false }
        $models = Invoke-RestMethod -Uri "$endpoint/v1/models" -NoProxy -TimeoutSec 2
        return ($settings.model -in @($models.data.id))
    } catch { return $false }
}

try {
    $ownedProcess = Get-OwnedProcess
    if ($Action -eq 'stop') {
        if ($ownedProcess) {
            Stop-Process -Id $ownedProcess.Id
            $ownedProcess.WaitForExit()
        }
        @{ status = 'stopped'; model = $settings.model } | ConvertTo-Json -Compress
        exit 0
    }
    if ($Action -eq 'status') {
        @{ status = $(if ($ownedProcess) { if (Test-ModelReady) { 'ready' } else { 'starting_or_unhealthy' } } else { 'stopped' });
           model = $settings.model; base_url = $settings.base_url; pid = $(if ($ownedProcess) { $ownedProcess.Id } else { $null });
           model_file = $settings.model_file; logs = $stateDirectory } | ConvertTo-Json -Compress
        exit 0
    }
    if (-not $ownedProcess) {
        if (Get-NetTCPConnection -State Listen -LocalPort $settings.port -ErrorAction SilentlyContinue) {
            throw "Port $($settings.port) is already in use; this helper will not replace the listener."
        }
        if (-not (Test-Path -LiteralPath $settings.server_executable -PathType Leaf)) {
            throw "Missing portable runtime: $($settings.server_executable)"
        }
        $hash = (Get-FileHash -LiteralPath $settings.model_file -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($hash -ne $settings.model_sha256) { throw 'Model SHA-256 differs from the configured revision.' }
        New-Item -ItemType Directory -Path $stateDirectory -Force | Out-Null
        $tempDirectory = Join-Path $stateDirectory 'tmp'
        New-Item -ItemType Directory -Path $tempDirectory -Force | Out-Null
        $arguments = @('--model', ('"' + $settings.model_file + '"'), '--alias', $settings.model,
                       '--host', '127.0.0.1', '--port', $settings.port,
                       '--ctx-size', $settings.context_size, '--parallel', '1',
                       '--n-gpu-layers', '99', '--batch-size', '512', '--ubatch-size', '128',
                       '--flash-attn', 'auto', '--reasoning', 'off', '--no-webui')
        $oldTemp = $env:TEMP
        $oldTmp = $env:TMP
        $oldCudaCache = $env:CUDA_CACHE_PATH
        try {
            $env:TEMP = $tempDirectory
            $env:TMP = $tempDirectory
            $env:CUDA_CACHE_PATH = Join-Path $tempDirectory 'cuda-cache'
            $ownedProcess = Start-Process -FilePath $settings.server_executable -ArgumentList $arguments `
                -WorkingDirectory (Split-Path -Parent $settings.server_executable) -WindowStyle Hidden `
                -RedirectStandardOutput (Join-Path $stateDirectory 'server.stdout.log') `
                -RedirectStandardError (Join-Path $stateDirectory 'server.stderr.log') -PassThru
        } finally {
            $env:TEMP = $oldTemp
            $env:TMP = $oldTmp
            $env:CUDA_CACHE_PATH = $oldCudaCache
        }
        @{ pid = $ownedProcess.Id; model = $settings.model; model_sha256 = $hash;
           executable = $settings.server_executable; started_at = [DateTime]::UtcNow.ToString('o') } |
            ConvertTo-Json | Set-Content -LiteralPath $receiptPath -Encoding utf8
    }
    $deadline = [DateTime]::UtcNow.AddSeconds(40)
    while ([DateTime]::UtcNow -lt $deadline) {
        if (Test-ModelReady) {
            @{ status = 'ready'; model = $settings.model; base_url = $settings.base_url; pid = $ownedProcess.Id;
               model_sha256 = $settings.model_sha256; logs = $stateDirectory } | ConvertTo-Json -Compress
            exit 0
        }
        if ($ownedProcess.HasExited) { throw "Model server exited; inspect $stateDirectory\server.stderr.log" }
        Start-Sleep -Milliseconds 500
    }
    throw "Model server is not ready yet; inspect $stateDirectory and run -Action status."
} catch {
    @{ status = 'error'; action = $Action; message = $_.Exception.Message } | ConvertTo-Json -Compress
    exit 1
}
