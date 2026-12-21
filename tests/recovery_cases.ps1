# Mock all OS boundaries. Run after the function definitions in network_recovery.ps1.
$up = [guid]'aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa'
$old = '{bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb}'
$deviceId = 'adapter\vwifimp_wfd\absent'
$private = [pscustomobject]@{IsIcsPrivate=$true;IsIcsPublic=$false;Connection=[pscustomobject]@{Guid=$old}}
$source = [pscustomobject]@{IsIcsPrivate=$false;IsIcsPublic=$true;Connection=[pscustomobject]@{Guid=$up.ToString('B')}}
$state = [pscustomobject]@{TetheringOperationalState='On';ClientCount=0}
$state | Add-Member ScriptMethod StopTetheringAsync { $this.TetheringOperationalState='Off'; 'stop' }
$state | Add-Member ScriptMethod StartTetheringAsync { $this.TetheringOperationalState='On'; 'start' }
$cfg = [pscustomobject]@{SharingEnabled=$true;SharingConnectionType=0}
$cfg | Add-Member ScriptMethod EnumPortMappings {
    [pscustomobject]@{Properties=[pscustomobject]@{Enabled=$false}}
    [pscustomobject]@{Properties=[pscustomobject]@{Enabled=$script:forward}}
}
$cfg | Add-Member ScriptMethod DisableSharing { $this.SharingEnabled=$false; $script:actions+='public' }
$row = [pscustomobject]@{IsIcsPrivate=$true;IsIcsPublic=$false;Connection="GUID=$old"}
$row | Add-Member ScriptMethod Put { $script:actions+='private'; if ($script:putError) { throw 'failed' } }
function Get-ShareRoles { if($row.IsIcsPrivate){ $private }; if($cfg.SharingEnabled){ $source } }
function Get-NetAdapter { [pscustomobject]@{PnPDeviceID='local\vwifimp_wfd\active';Status='Up';InterfaceGuid='{cccccccc-cccc-cccc-cccc-cccccccccccc}'} }
function Get-PnpDevice { [pscustomobject]@{InstanceId=$script:present} }
function Get-ItemProperty { [pscustomobject]@{PnPInstanceID=$deviceId} }
function Get-NetUDPEndpoint { [pscustomobject]@{LocalPort=$script:port; LocalAddress='0.0.0.0'} }
function Get-TetherManager { $state }
function Invoke-TetherOperation($op) { $script:actions+=$op; if ($op -eq 'stop' -and $script:reappear){$script:present=$deviceId} }
function Start-Sleep {}
function Get-WmiObject { $row }
function New-Object {
    [pscustomobject]@{EnumEveryConnection=@(1);NetConnectionProps={ $source.Connection };INetSharingConfigurationForINetConnection={ $cfg }}
}
function Assert-Case($ok,$name) { if (!$ok){ throw "Failed: $name. Actions: $script:actions" } }
function Reset-Fixture {
    $script:actions=@()
    $script:forward=$false
    $script:putError=$false
    $script:port=45678
    $script:present='present'
    $script:reappear=$false
    $cfg.SharingEnabled=$true
    $row.IsIcsPrivate=$true
    $state.ClientCount=0
    $state.TetheringOperationalState='On'
}
function Test-Blocked($name,$expected) {
    $failed=$false
    try { $null=Invoke-StaleShareRepair $up } catch { $failed=$true }
    Assert-Case ($failed -and ($script:actions -join ',') -eq $expected -and $state.TetheringOperationalState -eq 'On') $name
}
Reset-Fixture
$out=Invoke-StaleShareRepair $up
Assert-Case (($out -contains 'CLEARED') -and ($out -contains 'ON') -and ($actions -join ',') -eq 'stop,public,private,start') 'orphan pair'
Assert-Case ((Invoke-StaleShareRepair $up) -eq 'NONE') 'idempotent'
Reset-Fixture
$cfg.SharingEnabled=$false
$null=Invoke-StaleShareRepair $up
Assert-Case (($actions -join ',') -eq 'stop,private,start') 'only private'
Reset-Fixture
$state.ClientCount=1
Assert-Case ((Invoke-StaleShareRepair $up) -eq 'WAIT' -and !$actions.Count) 'busy'
Reset-Fixture
$port=67
Assert-Case ((Invoke-StaleShareRepair $up) -eq 'WAIT' -and !$actions.Count) 'listener back'
Reset-Fixture
$forward=$true
Test-Blocked 'active mapping' ''
Reset-Fixture
$present=$deviceId
Test-Blocked 'device present' ''
Reset-Fixture
$reappear=$true
Test-Blocked 'device returned after stop' 'stop,start'
Reset-Fixture
$putError=$true
Test-Blocked 'WMI failure' 'stop,public,private,start'
Reset-Fixture
$source.Connection.Guid='{dddddddd-dddd-dddd-dddd-dddddddddddd}'
Test-Blocked 'wrong source' ''
$nic=[pscustomobject]@{SettingID=$up.ToString('B');DHCPEnabled=$true;IPAddress=@('192.0.2.2');DefaultIPGateway=@('192.0.2.1');MACAddress='00:11:22:33:44:55'}
$script:renewed=0
function Get-CimInstance { $nic }
function Get-WinEvent {
    $e=[pscustomobject]@{Id=1002}
    $e | Add-Member ScriptMethod ToXml { "<Event><EventData><Data Name='HWAddress'>$script:macFromLog</Data></EventData></Event>" }
    $e
}
function Invoke-CimMethod { $script:renewed++; [pscustomobject]@{ReturnValue=0} }
$macFromLog='001122334466'
Assert-Case ((Invoke-EthernetRenew $up 12) -eq 'SKIP' -and !$renewed) 'wrong MAC'
$macFromLog='001122334455'
Assert-Case ((Invoke-EthernetRenew $up 12) -eq 'RENEW 1002' -and $renewed -eq 1) 'NACK'
$nic.DHCPEnabled=$false
Assert-Case ((Invoke-EthernetRenew $up 12) -eq 'SKIP' -and $renewed -eq 1) 'static'
$nic.DHCPEnabled=$true
$macFromLog=''
$nic.DefaultIPGateway=@()
$null=Invoke-EthernetRenew $up 12
Assert-Case ($renewed -eq 2) 'missing gateway'
'PASS'
