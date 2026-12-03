<#
.SYNOPSIS
Idempotently register or update the two NSSM services for OPC-UA-Bridge.

.DESCRIPTION
- OPCUABridge   : uvicorn src.api.main_v1_8:app, bound to 0.0.0.0:8000 (LAN accessible)
- OPCUAScheduler: reporter/scheduler_v3.py
- Existing services are updated in place. Nothing is deleted or recreated.
- If a service is not managed by NSSM, the script stops with an error.
- AppParameters are written directly to the registry instead of using quoted
  `nssm set` arguments, which historically gained extra backslashes.

.EXAMPLE
Run as Administrator:
  powershell -ExecutionPolicy Bypass -File .\install_service.ps1

Custom paths:
  powershell -ExecutionPolicy Bypass -File .\install_service.ps1 -PythonExe "D:\Python313\python.exe" -NssmExe "D:\Tools\nssm.exe"
#>

[CmdletBinding()]
param(
    [string]$ProjectDir = $PSScriptRoot,
    [string]$PythonExe = 'D:\opcua_venv\Scripts\python.exe',
    [string]$NssmExe = 'D:\Tools\nssm.exe'
)

$ErrorActionPreference = 'Stop'

function Assert-Administrator {
    $principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
    if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
        throw 'Run this script as Administrator.'
    }
}

function Assert-File([string]$Path, [string]$Label) {
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        throw "Missing ${Label}: $Path"
    }
}

function Set-RegistryValue([string]$Key, [string]$Name, $Value, [string]$Type = 'String') {
    if (-not (Test-Path -LiteralPath $Key)) {
        New-Item -Path $Key -Force | Out-Null
    }
    New-ItemProperty -Path $Key -Name $Name -Value $Value -PropertyType $Type -Force | Out-Null
}

function Install-OrUpdateService {
    param(
        [string]$Name,
        [string]$DisplayName,
        [string]$Description,
        [string]$AppParameters,
        [string]$StdOut,
        [string]$StdErr,
        [int]$RestartDelay
    )

    $serviceKey = "HKLM:\SYSTEM\CurrentControlSet\Services\$Name"
    $paramKey = "$serviceKey\Parameters"
    $service = Get-Service -Name $Name -ErrorAction SilentlyContinue

    if ($null -eq $service) {
        Write-Host "[-] Installing service $Name ..."
        & $NssmExe install $Name $PythonExe | Out-Null
        if ($LASTEXITCODE -ne 0) {
            throw "nssm install $Name failed with exit code $LASTEXITCODE"
        }
        $service = Get-Service -Name $Name -ErrorAction Stop
    }
    else {
        Write-Host "[=] Service $Name exists; updating parameters only ..."
        $imagePath = (Get-ItemProperty -Path $serviceKey -Name ImagePath -ErrorAction SilentlyContinue).ImagePath
        if ($imagePath -and $imagePath -notmatch 'nssm\.exe') {
            throw "Service $Name is not managed by NSSM (ImagePath=$imagePath). Stopping."
        }
    }

    Set-RegistryValue $paramKey 'Application' $PythonExe
    Set-RegistryValue $paramKey 'AppDirectory' $ProjectDir
    Set-RegistryValue $paramKey 'AppParameters' $AppParameters
    Set-RegistryValue $paramKey 'AppStdout' $StdOut
    Set-RegistryValue $paramKey 'AppStderr' $StdErr
    Set-RegistryValue $paramKey 'AppRotateFiles' 1 'DWord'
    Set-RegistryValue $paramKey 'AppRotateOnline' 1 'DWord'
    Set-RegistryValue $paramKey 'AppRotateBytes' 104857600 'DWord'
    Set-RegistryValue $paramKey 'AppRestartDelay' $RestartDelay 'DWord'

    Set-RegistryValue $serviceKey 'DisplayName' $DisplayName
    Set-RegistryValue $serviceKey 'Description' $Description
    Set-RegistryValue $serviceKey 'Start' 2 'DWord'

    $service = Get-Service -Name $Name -ErrorAction Stop
    if ($service.Status -ne 'Running') {
        Start-Service -Name $Name
        $service = Get-Service -Name $Name
    }
    Write-Host "[+] $Name ready ($($service.Status))"
}

Assert-Administrator
Assert-File $PythonExe 'Python executable'
Assert-File $NssmExe 'NSSM executable'
Assert-File (Join-Path $ProjectDir 'src\api\main_v1_8.py') 'V1.8 backend entry'
Assert-File (Join-Path $ProjectDir 'reporter\scheduler_v3.py') 'V3 scheduler'

$logsDir = Join-Path $ProjectDir 'logs'
if (-not (Test-Path -LiteralPath $logsDir -PathType Container)) {
    New-Item -Path $logsDir -ItemType Directory -Force | Out-Null
}
Write-Host "[=] Project directory: $ProjectDir"

Install-OrUpdateService `
    -Name 'OPCUABridge' `
    -DisplayName 'OPCUABridge' `
    -Description 'OPC UA REST API Bridge (V1.8 / 0.0.0.0:8000)' `
    -AppParameters '-m uvicorn src.api.main_v1_8:app --host 0.0.0.0 --port 8000' `
    -StdOut (Join-Path $logsDir 'bridge_stdout.log') `
    -StdErr (Join-Path $logsDir 'bridge_stderr.log') `
    -RestartDelay 60000

Install-OrUpdateService `
    -Name 'OPCUAScheduler' `
    -DisplayName 'OPCUAScheduler' `
    -Description 'OPC UA Bridge report scheduler (scheduler_v3)' `
    -AppParameters 'reporter/scheduler_v3.py' `
    -StdOut (Join-Path $logsDir 'scheduler_stdout.log') `
    -StdErr (Join-Path $logsDir 'scheduler_stderr.log') `
    -RestartDelay 5000

Write-Host '[OK] Both services are registered or updated.'
Write-Host '[!] If Tailscale Serve is used, re-run the tailscale serve command after service restart.'
