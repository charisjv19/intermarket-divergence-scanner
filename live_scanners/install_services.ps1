<#
.SYNOPSIS
  Install (or rebuild) the NSSM Windows services for the live scanners.

  SMTScanner_v881  ->  python -m live_scanners.v881
  SMTScanner_v811  ->  python -m live_scanners.v811

  Each service runs the repo's .venv Python from the repo root, starts on boot
  (delayed auto-start, so the network is up), restarts 10s after a crash, and
  logs stdout+stderr to live_scanners\logs\<service>.log, rotated at service start once over 10 MB.

  Secrets are NOT stored in the service: the runner loads the repo-root .env
  itself (live_scanners/runner.py: load_local_env), so editing .env and
  restarting the service is enough.

  Paths come from this script's own location ($PSScriptRoot): the repo root is
  its parent folder, and Python is <repo>\.venv\Scripts\python.exe. Create the
  .venv and .env first (see README "Run it yourself").

  Run elevated:   powershell -ExecutionPolicy Bypass -File live_scanners\install_services.ps1 [-Start]
  Remove:         powershell -ExecutionPolicy Bypass -File live_scanners\install_services.ps1 -Remove
  Custom names:   ... install_services.ps1 -V881ServiceName MyScanner881 -V811ServiceName MyScanner811
  (-Remove must be given the same names that were installed.)
#>
param(
    [string]$V881ServiceName = 'SMTScanner_v881',
    [string]$V811ServiceName = 'SMTScanner_v811',
    [switch]$Start,
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$Repo = Split-Path -Parent $PSScriptRoot
$Python = Join-Path $Repo '.venv\Scripts\python.exe'
$LogDir = Join-Path $Repo 'live_scanners\logs'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
Start-Transcript -Path (Join-Path $LogDir 'install_services.log') -Append | Out-Null

try {
    $admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole(
        [Security.Principal.WindowsBuiltInRole]::Administrator)
    if (-not $admin) { throw 'Run this script as Administrator.' }

    $Services = @(
        @{ Name = $V881ServiceName; Module = 'live_scanners.v881'; Label = 'v8.8.1' },
        @{ Name = $V811ServiceName; Module = 'live_scanners.v811'; Label = 'v8.11' }
    )

    # Locate NSSM; install machine-wide from the winget source if missing.
    function Find-Nssm {
        $cmd = Get-Command nssm -ErrorAction SilentlyContinue
        if ($cmd) { return $cmd.Source }
        $roots = @("$env:ProgramFiles\WinGet\Links", "$env:ProgramFiles\WinGet\Packages",
                   "$env:LOCALAPPDATA\Microsoft\WinGet\Links", "$env:LOCALAPPDATA\Microsoft\WinGet\Packages")
        foreach ($r in $roots) {
            if (Test-Path $r) {
                $hit = Get-ChildItem -Path $r -Recurse -Filter nssm.exe -ErrorAction SilentlyContinue |
                    Where-Object { $_.FullName -notmatch '\\win32\\' } | Select-Object -First 1
                if ($hit) { return $hit.FullName }
            }
        }
        return $null
    }
    if (-not $Remove -and -not (Test-Path (Join-Path $Repo '.env'))) {
        Write-Warning "No .env in $Repo - the services will start but cannot log in or post to Slack. Copy .env.example to .env first."
    }

    $Nssm = Find-Nssm
    if (-not $Nssm -and -not $Remove) {
        Write-Host 'NSSM not found; installing NSSM.NSSM (machine scope) from the winget source...'
        winget install --id NSSM.NSSM -e --source winget --scope machine --disable-interactivity
        $Nssm = Find-Nssm
        if (-not $Nssm) { throw 'NSSM install finished but nssm.exe was not found.' }
    }
    Write-Host "NSSM: $Nssm"

    foreach ($svc in $Services) {
        $name = $svc.Name
        if (Get-Service $name -ErrorAction SilentlyContinue) {
            Write-Host "Removing existing $name"
            & $Nssm stop $name confirm | Out-Null
            & $Nssm remove $name confirm | Out-Null
        }
        if ($Remove) { continue }

        if (-not (Test-Path $Python)) { throw "Missing $Python" }
        $log = Join-Path $LogDir "$name.log"
        Write-Host "Installing $name -> $Python -m $($svc.Module)"
        & $Nssm install $name $Python "-m $($svc.Module)" | Out-Null
        $settings = @(
            @('AppDirectory', $Repo),
            @('DisplayName', "SMT Scanner $($svc.Label) (live)"),
            @('Description', "Live SMT divergence scanner $($svc.Label): ProjectX 1m bars -> Slack + permanent signal log."),
            @('Start', 'SERVICE_DELAYED_AUTO_START'),
            @('AppStdout', $log),
            @('AppStderr', $log),
            @('AppRotateFiles', '1'),
            # Rotate only when the service starts. With online rotation NSSM 2.24
            # reads output through its own pipe thread and hangs in Stop Pending
            # when stopping the venv launcher -> python.exe process chain.
            @('AppRotateOnline', '0'),
            @('AppRotateBytes', '10485760'),
            @('AppRestartDelay', '10000'),
            @('AppThrottle', '5000')
        )
        foreach ($s in $settings) { & $Nssm set $name $s[0] $s[1] | Out-Null }
        & $Nssm set $name AppExit Default Restart | Out-Null
        & $Nssm set $name AppEnvironmentExtra 'PYTHONUNBUFFERED=1' 'PYTHONUTF8=1' | Out-Null
        # If nssm.exe itself dies, let the Service Control Manager restart it too.
        sc.exe failure $name reset= 86400 actions= restart/10000/restart/10000/restart/10000 | Out-Null

        if ($Start) {
            Write-Host "Starting $name"
            & $Nssm start $name | Out-Null
        }
    }

    Get-Service -Name ($Services | ForEach-Object { $_.Name }) -ErrorAction SilentlyContinue | Format-Table Name, Status, StartType -AutoSize | Out-String | Write-Host
    Write-Host 'DONE'
}
catch {
    Write-Host "FAILED: $_"
    exit 1
}
finally {
    Stop-Transcript | Out-Null
}
