<#
.SYNOPSIS
  Make the staging VM reachable from the PC's own LAN (a phone on the same Wi-Fi) for the owner's
  phone check, or take that away again. Run elevated through Invoke-Elevated.ps1.
.DESCRIPTION
  The VM sits behind the Hyper-V NAT switch, so it is not on the LAN by itself and the PC's network
  is not reconfigured. This adds, for TCP port $ListenPort only:
    - a netsh port proxy 0.0.0.0:$ListenPort -> <VM address>:443
    - one Windows Defender Firewall inbound rule, "Clinic staging rig (synthetic)", scoped to the
      Private profile and the local subnet.
  -Remove deletes both. Nothing else on the PC is touched. The exposure ends when the rule is removed;
  it also stops being useful when the VM address changes (run again, or remove).
#>
param(
  [Parameter(Mandatory)] [string]$VmAddress,
  [int]$ListenPort = 8443,
  [switch]$Remove
)
$ErrorActionPreference = 'Stop'
$rule = 'Clinic staging rig (synthetic)'

# Through Start-Process: a direct call of netsh with its error stream redirected failed with
# "Program 'netsh.exe' failed to run: Access is denied" inside the elevated process on this PC.
function Invoke-Netsh([string[]]$ArgumentList) {
  $p = Start-Process -FilePath (Join-Path $env:SystemRoot 'System32\netsh.exe') -ArgumentList $ArgumentList -Wait -PassThru -NoNewWindow
  return $p.ExitCode
}

$null = Invoke-Netsh @('interface', 'portproxy', 'delete', 'v4tov4', "listenport=$ListenPort", 'listenaddress=0.0.0.0')
Get-NetFirewallRule -DisplayName $rule -ErrorAction SilentlyContinue | Remove-NetFirewallRule
if ($Remove) { "removed port proxy and firewall rule for $ListenPort"; exit 0 }

if ((Invoke-Netsh @('interface', 'portproxy', 'add', 'v4tov4', "listenport=$ListenPort", 'listenaddress=0.0.0.0', 'connectport=443', "connectaddress=$VmAddress")) -ne 0) { throw "netsh portproxy add failed" }
New-NetFirewallRule -DisplayName $rule -Direction Inbound -Action Allow -Protocol TCP -LocalPort $ListenPort `
  -Profile Private -RemoteAddress LocalSubnet -Description 'Owner phone check of the synthetic staging VM; remove with Expose-OnLan.ps1 -Remove' | Out-Null
$lan = (Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway -and $_.NetAdapter.Status -eq 'Up' } | ForEach-Object { $_.IPv4Address.IPAddress }) -join ','
"exposed https://<this PC>:$ListenPort -> ${VmAddress}:443 ; PC LAN address(es): $lan"
