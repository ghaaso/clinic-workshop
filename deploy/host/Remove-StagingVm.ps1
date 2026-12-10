<#
.SYNOPSIS
  Delete the staging VM and its disk (rig state only: the VM directory under RigHome\vms\<Name>).
  Run elevated through Invoke-Elevated.ps1. Refuses any VM whose files are not under RigHome.
#>
param(
  [Parameter(Mandatory)] [string]$Name,
  [Parameter(Mandatory)] [string]$RigHome
)
$ErrorActionPreference = 'Stop'
$vmDir = Join-Path $RigHome "vms\$Name"
$vm = Get-VM -Name $Name -ErrorAction SilentlyContinue
if ($vm) {
  $paths = @($vm.Path) + @((Get-VMHardDiskDrive -VMName $Name).Path)
  foreach ($p in $paths) {
    if ($p -and -not ([IO.Path]::GetFullPath($p)).StartsWith([IO.Path]::GetFullPath($RigHome), [StringComparison]::OrdinalIgnoreCase)) {
      throw "refusing to remove VM $Name : $p is outside the rig directory $RigHome"
    }
  }
  if ($vm.State -ne 'Off') { Stop-VM -Name $Name -TurnOff -Force }
  Remove-VM -Name $Name -Force
}
# A disk left mounted by an interrupted creation would keep the file locked.
try { Dismount-VHD -Path (Join-Path $vmDir 'disk.vhdx') -ErrorAction Stop } catch { }
foreach ($f in @('disk.vhdx')) { Remove-Item -Path (Join-Path $vmDir $f) -Force -ErrorAction SilentlyContinue }
Remove-Item -Path (Join-Path $vmDir 'Virtual Machines'), (Join-Path $vmDir 'Snapshots'), (Join-Path $vmDir 'Virtual Hard Disks') -Recurse -Force -ErrorAction SilentlyContinue
Remove-Item -Path (Join-Path $RigHome "vms\$Name.ip") -Force -ErrorAction SilentlyContinue
"removed $Name"
