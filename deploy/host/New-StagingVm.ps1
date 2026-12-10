<#
.SYNOPSIS
  Create the staging VM (Hyper-V generation 2) from the prepared base image and the cloud-init seed.
  Run elevated, through Invoke-Elevated.ps1 (see rig.sh). With -Replace an existing VM of the same
  name is removed first; without it an existing VM is an error.
.DESCRIPTION
  Sized to the production budget in docs/technical-plan/operations-and-costs.md: 2 vCPU, 2 GB RAM
  (static, so memory findings transfer), 20 GB disk, no swap inside the guest. The NAT "Default
  Switch" is used so the PC's own network is not reconfigured; LAN access for the phone check is a
  separate, removable step (Expose-OnLan.ps1).
#>
param(
  [Parameter(Mandatory)] [string]$Name,
  [Parameter(Mandatory)] [string]$RigHome,
  [int]$CpuCount = 2,
  [int]$MemoryMB = 2048,
  [int]$CpuCapPercent = 100,
  [int]$DiskGB = 20,
  [string]$SwitchName = 'Default Switch',
  [int]$IpWaitSeconds = 420,
  [switch]$Replace
)
$ErrorActionPreference = 'Stop'
if ($Replace) { & (Join-Path $PSScriptRoot 'Remove-StagingVm.ps1') -Name $Name -RigHome $RigHome }
$vmDir = Join-Path $RigHome "vms\$Name"
$base = Join-Path $RigHome 'base\debian12-base.vhdx'
$seedSrc = Join-Path $RigHome "seed-build\$Name\seed.iso"
$seed = Join-Path $vmDir 'seed.iso'
$disk = Join-Path $vmDir 'disk.vhdx'
$ipFile = Join-Path $RigHome "vms\$Name.ip"
if (-not (Test-Path $base)) { throw "base image missing: run deploy/host/prepare-base-image.sh" }
if (-not (Test-Path $seedSrc)) { throw "seed ISO missing: run deploy/host/make-seed.sh" }
New-Item -ItemType Directory -Force -Path $vmDir | Out-Null
Copy-Item -Path $seedSrc -Destination $seed -Force
if (Get-VM -Name $Name -ErrorAction SilentlyContinue) { throw "VM $Name already exists; run Remove-StagingVm.ps1 first" }

# Hyper-V refuses a disk file whose ACL carries the inherited AppContainer-capability entry
# (S-1-15-3-...) that this PC's AppData\Local tree hands down: Get-VHD, Mount-DiskImage and New-VM all
# report "is not an existing virtual hard disk file". A file Hyper-V creates itself has an explicit ACL,
# so the copy gets the same one (inheritance removed; SYSTEM, Administrators and the current user).
Write-Output 'copying the base disk'
Copy-Item -Path $base -Destination $disk -Force
$me = [Security.Principal.WindowsIdentity]::GetCurrent().Name
icacls $disk /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' "${me}:F" | Out-Null

# Deterministic MAC (locally administered) so the address can be found from the host's neighbour table.
$h = [BitConverter]::ToString([Security.Cryptography.SHA1]::Create().ComputeHash([Text.Encoding]::UTF8.GetBytes($Name))).Replace('-', '')
$mac = '02' + $h.Substring(0, 10)

Write-Output 'creating the VM'
New-VM -Name $Name -Generation 2 -MemoryStartupBytes ($MemoryMB * 1MB) -VHDPath $disk -SwitchName $SwitchName -Path (Join-Path $RigHome 'vms') | Out-Null
Set-VMMemory -VMName $Name -DynamicMemoryEnabled $false -StartupBytes ($MemoryMB * 1MB)
Set-VMProcessor -VMName $Name -Count $CpuCount -Maximum $CpuCapPercent
# Secure Boot off: with the Microsoft UEFI CA template the Debian 12 cloud image never reached the
# kernel on this PC (no heartbeat, no disk writes after 9 minutes); with it off the guest booted at once.
# A hosted VM's firmware is the provider's; this is a rehearsal setting, recorded as an S11 finding.
Set-VMFirmware -VMName $Name -EnableSecureBoot Off
Set-VMNetworkAdapter -VMName $Name -StaticMacAddress $mac
Set-VM -Name $Name -CheckpointType Disabled -AutomaticStopAction ShutDown -AutomaticStartAction Nothing
Enable-VMIntegrationService -VMName $Name -Name 'Guest Service Interface', 'Heartbeat', 'Shutdown', 'Time Synchronization', 'Key-Value Pair Exchange'
Add-VMDvdDrive -VMName $Name -Path $seed
$hd = Get-VMHardDiskDrive -VMName $Name
Set-VMFirmware -VMName $Name -FirstBootDevice $hd
Start-VM -Name $Name
# The first boot of a newly created VM hung before the kernel on this PC in three of three creations (no
# heartbeat, the disk never written); a single power cycle made it boot in under 90 s every time. Wait for
# the heartbeat and power-cycle once if it does not come.
function Wait-Heartbeat([int]$Seconds) {
  $until = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $until) {
    if ((Get-VMIntegrationService -VMName $Name -Name Heartbeat).PrimaryStatusDescription -eq 'OK') { return $true }
    Start-Sleep -Seconds 5
  }
  return $false
}
if (-not (Wait-Heartbeat 75)) {
  Write-Output 'no heartbeat after 75 s on the first boot: power-cycling once'
  Stop-VM -Name $Name -TurnOff -Force
  Start-VM -Name $Name
  if (-not (Wait-Heartbeat 120)) { throw "no heartbeat from $Name after a power cycle (check the VM console)" }
}

# Wait for the guest to report an IPv4 address (hyperv-daemons are installed by cloud-init on first boot).
$deadline = (Get-Date).AddSeconds($IpWaitSeconds)
$ip = $null
$macDashed = ($mac -replace '(..)(?!$)', '$1-')
while ((Get-Date) -lt $deadline -and -not $ip) {
  Start-Sleep -Seconds 5
  $addrs = (Get-VMNetworkAdapter -VMName $Name).IPAddresses | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' -and $_ -notmatch '^169\.254\.' }
  if ($addrs) { $ip = @($addrs)[0]; break }
  # Fallback: the host's neighbour table, by MAC, then the Default Switch DNS name.
  $nb = Get-NetNeighbor -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.LinkLayerAddress -eq $macDashed -and $_.State -notin 'Unreachable', 'Incomplete' }
  if ($nb) { $ip = @($nb)[0].IPAddress; break }
  try { $r = Resolve-DnsName "$Name.mshome.net" -Type A -ErrorAction Stop; if ($r) { $ip = @($r)[0].IPAddress; break } } catch { }
}
if (-not $ip) { throw "no address for $Name after $IpWaitSeconds s (check the VM console)" }
Set-Content -Path $ipFile -Value $ip -Encoding ascii -NoNewline
$vm = Get-VM -Name $Name
"created $Name  vCPU=$($vm.ProcessorCount)  RAM=$([int]($vm.MemoryStartup/1MB))MB  disk=$([int]((Get-VHD $disk).Size/1GB))GB  mac=$mac  ip=$ip"
