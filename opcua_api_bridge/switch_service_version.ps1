<#
.SYNOPSIS
Switch OPCUABridge backend entry version (v1_7 <-> v1_8). No source edits.
.DESCRIPTION
Only updates NSSM AppParameters and Description, then restarts and waits.
Rollback: powershell -ExecutionPolicy Bypass -File .\switch_service_version.ps1 -TargetVersion v1_7
#>
[CmdletBinding()]
param(
    [ValidateSet('v1_7', 'v1_8')]
    [string]$TargetVersion = 'v1_8'
)

$ErrorActionPreference = 'Stop'

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    throw 'Run as Administrator.'
}

$projectDir = $PSScriptRoot
$entry = "src.api.main_$($TargetVersion):app"
$entryFile = Join-Path $projectDir ("src\api\main_$($TargetVersion).py")
if (-not (Test-Path -LiteralPath $entryFile -PathType Leaf)) {
    throw "Entry file not found: $entryFile"
}

$serviceName = 'OPCUABridge'
$paramKey = "HKLM:\SYSTEM\CurrentControlSet\Services\$serviceName\Parameters"
$serviceKey = "HKLM:\SYSTEM\CurrentControlSet\Services\$serviceName"
if (-not (Test-Path -LiteralPath $paramKey)) {
    throw "Service not installed or NSSM parameter key missing: $paramKey"
}

$oldParams = (Get-ItemProperty -Path $paramKey -Name AppParameters).AppParameters
Write-Host "[=] Old AppParameters: $oldParams"
Write-Host "[=] New AppParameters: -m uvicorn $entry --host 0.0.0.0 --port 8000"

Stop-Service -Name $serviceName -ErrorAction Stop
New-ItemProperty -Path $paramKey -Name 'AppParameters' -Value "-m uvicorn $entry --host 0.0.0.0 --port 8000" -PropertyType String -Force | Out-Null
New-ItemProperty -Path $serviceKey -Name 'Description' -Value "OPC UA REST API Bridge ($($TargetVersion.ToUpper()) / 0.0.0.0:8000)" -PropertyType String -Force | Out-Null
Start-Service -Name $serviceName -ErrorAction Stop

$deadline = (Get-Date).AddSeconds(30)
do {
    Start-Sleep -Milliseconds 800
    $svc = Get-Service -Name $serviceName
} while ($svc.Status -ne 'Running' -and (Get-Date) -lt $deadline)

if ($svc.Status -ne 'Running') {
    throw "Service did not reach Running in 30s. Status: $($svc.Status). Check logs/bridge_stderr.log"
}

$newParams = (Get-ItemProperty -Path $paramKey -Name AppParameters).AppParameters
Write-Host "[+] Switched: $serviceName = $newParams ($($svc.Status))"
