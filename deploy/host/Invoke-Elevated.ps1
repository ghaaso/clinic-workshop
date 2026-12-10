<#
.SYNOPSIS
  Run one PowerShell script file elevated (a single UAC prompt on the owner's desktop), wait for it,
  copy its output to a log file and return its exit code.
.DESCRIPTION
  Hyper-V and firewall changes need administrator rights; this session and the rig scripts run
  unelevated. Only the three host scripts that create or remove the VM or change the Windows
  firewall are ever run through this wrapper. It never runs a command string from the caller,
  only a script file, so what is elevated is always readable in the repository.
#>
param(
  [Parameter(Mandatory)] [string]$Script,
  [Parameter(Mandatory)] [string]$LogDir,
  [string]$ArgLine = ''
)
$ErrorActionPreference = 'Stop'
New-Item -ItemType Directory -Force -Path $LogDir | Out-Null
$stamp = Get-Date -Format 'yyyyMMddTHHmmss'
$log = Join-Path $LogDir ("{0}-{1}.log" -f [IO.Path]::GetFileNameWithoutExtension($Script), $stamp)
$exitFile = "$log.exit"

# The elevated child writes everything to $log and its exit code to $exitFile.
# $ArgLine is built by rig.sh from literal switch names and single-quoted values (see ps_elevated).
$quoted = $ArgLine
$inner = "`$ok = `$true; try { & '$($Script -replace "'", "''")' $quoted *>&1 | Tee-Object -FilePath '$log'; if (`$LASTEXITCODE) { `$ok = `$false } } catch { (`$_ | Out-String) | Tee-Object -FilePath '$log' -Append; `$ok = `$false }; Set-Content -Path '$exitFile' -Value `$(if (`$ok) { 0 } else { 1 })"
$p = Start-Process -FilePath powershell.exe -Verb RunAs -WindowStyle Hidden -PassThru -Wait `
  -ArgumentList @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', $inner)
if (Test-Path $log) { Get-Content $log }
if (Test-Path $exitFile) { exit ([int](Get-Content $exitFile)) }
Write-Error "elevated run produced no exit code (UAC declined or the script failed to start)"
exit 1
