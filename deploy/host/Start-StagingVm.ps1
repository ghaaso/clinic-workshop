<#
.SYNOPSIS
  Start an existing staging VM (for example after the PC rebooted: the rig's VMs do not start by
  themselves) and record its address. Run elevated, through Invoke-Elevated.ps1 (rig.sh start).
.DESCRIPTION
  The Default Switch is recreated at every boot of the PC, usually with a different subnet, so the VM's
  address changes. After this script the application's allowed hosts, the certificate's names, the
  firewall's SSH source subnet and the LAN port proxy still describe the old address: run
  `rig.sh provision HEAD` (idempotent) and `rig.sh expose` again.
#>
param(
  [Parameter(Mandatory)] [string]$Name,
  [Parameter(Mandatory)] [string]$RigHome,
  [int]$IpWaitSeconds = 300
)
$ErrorActionPreference = 'Stop'
$vm = Get-VM -Name $Name
if ($vm.State -ne 'Running') { Start-VM -Name $Name }
$mac = (Get-VMNetworkAdapter -VMName $Name).MacAddress
$macDashed = ($mac -replace '(..)(?!$)', '$1-')
$deadline = (Get-Date).AddSeconds($IpWaitSeconds)
$ip = $null
while ((Get-Date) -lt $deadline -and -not $ip) {
  Start-Sleep -Seconds 5
  $addrs = (Get-VMNetworkAdapter -VMName $Name).IPAddresses | Where-Object { $_ -match '^\d+\.\d+\.\d+\.\d+$' -and $_ -notmatch '^169\.254\.' }
  if ($addrs) { $ip = @($addrs)[0]; break }
  $nb = Get-NetNeighbor -AddressFamily IPv4 -ErrorAction SilentlyContinue | Where-Object { $_.LinkLayerAddress -eq $macDashed -and $_.State -notin 'Unreachable', 'Incomplete' }
  if ($nb) { $ip = @($nb)[0].IPAddress; break }
}
if (-not $ip) { throw "no address for $Name after $IpWaitSeconds s" }
Set-Content -Path (Join-Path $RigHome "vms\$Name.ip") -Value $ip -Encoding ascii -NoNewline
"started $Name  ip=$ip"
