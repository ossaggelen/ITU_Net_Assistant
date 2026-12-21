# Windows PowerShell 5.1. These functions are called only on repeated failures.
$ErrorActionPreference = 'Stop'

function Get-RecentDhcpFailure($mac) {
    $filter = @{LogName='Microsoft-Windows-Dhcp-Client/Admin'; Id=1002,1003; StartTime=(Get-Date).AddMinutes(-2)}
    $events = Get-WinEvent -FilterHashtable $filter -MaxEvents 32 -ErrorAction SilentlyContinue
    foreach ($event in $events) {
        $address = ([xml]$event.ToXml()).Event.EventData.Data | Where-Object Name -eq 'HWAddress'
        if ($address.InnerText -eq ($mac -replace '[:-]', '')) { return $event.Id }
    }
}

function Invoke-EthernetRenew([guid]$AdapterId, [int]$Index) {
    $nic = Get-CimInstance Win32_NetworkAdapterConfiguration -Filter "InterfaceIndex=$Index"
    if (-not $nic -or $nic.SettingID -ne $AdapterId.ToString('B') -or
        -not $nic.DHCPEnabled -or -not $nic.MACAddress) { return 'SKIP' }
    $eventId = Get-RecentDhcpFailure $nic.MACAddress
    $ip = @($nic.IPAddress | Where-Object { $_ -match '^\d+\.' -and $_ -notlike '169.254.*' })
    $gateway = @($nic.DefaultIPGateway | Where-Object { $_ -match '^\d+\.' })
    if (!$eventId -and $ip.Count -and $gateway.Count) { return 'SKIP' }
    # One interface only. Never release the lease or change static addresses.
    Write-Output "RENEW $eventId"
    $result = Invoke-CimMethod -InputObject $nic -MethodName RenewDHCPLease
    if ($result.ReturnValue -ne 0) { throw "DHCP renewal returned $($result.ReturnValue)" }
}

function Get-ShareRoles {
    Get-CimInstance -Namespace root\Microsoft\HomeNet -ClassName HNet_ConnectionProperties |
        Where-Object { $_.IsIcsPrivate -or $_.IsIcsPublic }
}

function Get-StalePrivateId($roles, [guid]$upstream) {
    $private = @($roles | Where-Object IsIcsPrivate)
    $public = @($roles | Where-Object IsIcsPublic)
    if ($private.Count -eq 0 -and $public.Count -eq 0) { return }
    if ($private.Count -ne 1 -or $public.Count -gt 1 -or
        ($public.Count -eq 1 -and $public[0].Connection.Guid -ne $upstream.ToString('B'))) {
        throw 'Other ICS roles'
    }
    $id = ([guid]$private[0].Connection.Guid).ToString('B')
    if ($id -eq $upstream.ToString('B') -or $id -eq [guid]::Empty.ToString('B')) { throw 'Invalid private adapter' }
    $key = "HKLM:\SYSTEM\CurrentControlSet\Control\Network\{4D36E972-E325-11CE-BFC1-08002BE10318}\$id\Connection"
    $device = (Get-ItemProperty -LiteralPath $key).PnPInstanceID
    $present = @(Get-PnpDevice -Class Net -PresentOnly)
    $adapters = @(Get-NetAdapter -IncludeHidden)
    if ($device -notlike '*\vwifimp_wfd\*' -or !$present.Count -or !$adapters.Count -or
        $device -in $present.InstanceId -or $device -in $adapters.PnPDeviceID -or $id -in $adapters.InterfaceGuid) {
        throw 'Private adapter is not a missing Wi-Fi Direct device'
    }
    return $id
}

function Get-UnpairedPublicShare([guid]$upstream) {
    $manager = New-Object -ComObject HNetCfg.HNetShare
    $share = $null
    $seen = $false
    foreach ($connection in $manager.EnumEveryConnection) {
        $props = $manager.NetConnectionProps.Invoke($connection)
        $cfg = $manager.INetSharingConfigurationForINetConnection.Invoke($connection)
        if ($null -eq $cfg.SharingEnabled -or !$props.Guid) { throw 'Cannot read ICS state' }
        $isSource = $props.Guid -eq $upstream.ToString('B')
        if ($isSource) { $seen = $true }
        if (!$cfg.SharingEnabled) { continue }
        if (!$isSource -or $cfg.SharingConnectionType -ne 0 -or $share) { throw 'Other connection shared' }
        $mappings = $cfg.EnumPortMappings(0)
        $checked = 0
        foreach ($mapping in $mappings) {
            if ($mapping.Properties.Enabled -ne $false) { throw 'Active or unknown port mapping' }
            $checked++
        }
        if ($null -eq $mappings -or $checked -ne $mappings.Count) { throw 'Incomplete port mapping data' }
        $share = $cfg
    }
    if (!$seen) { throw 'Cannot verify upstream' }
    return $share
}

function Get-TetherManager([guid]$upstream) {
    $cp = [Windows.Networking.Connectivity.NetworkInformation, Windows.Networking.Connectivity, ContentType=WindowsRuntime]::GetInternetConnectionProfile()
    if ($cp.NetworkAdapter.NetworkAdapterId -ne $upstream) { throw 'Upstream changed' }
    [Windows.Networking.NetworkOperators.NetworkOperatorTetheringManager, Windows.Networking.NetworkOperators, ContentType=WindowsRuntime]::CreateFromConnectionProfile($cp)
}

function Invoke-TetherOperation($op) {
    Add-Type -AssemblyName System.Runtime.WindowsRuntime
    $m = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
        $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1'
    })[0].MakeGenericMethod([Windows.Networking.NetworkOperators.NetworkOperatorTetheringOperationResult])
    $task = $m.Invoke($null, @($op))
    if (!$task.Wait(30000) -or $task.Result.Status.ToString() -ne 'Success') { throw 'Tethering operation failed' }
}

function Test-IdleBrokenHotspot($tm) {
    $active = @(Get-NetAdapter -IncludeHidden | Where-Object { $_.Status -eq 'Up' -and $_.PnPDeviceID -like '*\vwifimp_wfd\*' })
    if ($active.Count -ne 1) { return $false }
    $ports = @(Get-NetUDPEndpoint)
    if (!$ports.Count -or ($ports | Where-Object { $_.LocalPort -in 53,67 -and $_.LocalAddress -match '^\d+\.' })) { return $false }
    return ($tm.TetheringOperationalState.ToString() -eq 'On' -and $tm.ClientCount -eq 0)
}

function Get-PrivateRole($id) {
    # The legacy HomeNet provider needs Put() for disconnected devices.
    $rows = @(Get-WmiObject -Namespace root\Microsoft\HomeNet -Class HNet_ConnectionProperties |
        Where-Object { $_.IsIcsPrivate -and !$_.IsIcsPublic -and $_.Connection -like "*$id*" })
    if ($rows.Count -ne 1) { throw 'Private role changed' }
    return $rows[0]
}

function Invoke-StaleShareRepair([guid]$upstream) {
    $id = Get-StalePrivateId @(Get-ShareRoles) $upstream
    if (!$id) { return 'NONE' }
    $tm = Get-TetherManager $upstream
    if (!(Test-IdleBrokenHotspot $tm)) { return 'WAIT' }
    $null = Get-UnpairedPublicShare $upstream
    if (!(Test-IdleBrokenHotspot $tm)) { return 'WAIT' }
    Write-Output "STOPPING $id"
    try {
        Invoke-TetherOperation ($tm.StopTetheringAsync())
        Start-Sleep -Seconds 4
        $tm = Get-TetherManager $upstream
        if ($tm.TetheringOperationalState.ToString() -ne 'Off' -or $tm.ClientCount -ne 0) { throw 'Hotspot not off' }
        if ((Get-StalePrivateId @(Get-ShareRoles) $upstream) -ne $id) { throw 'Share changed' }
        # Confirm that the WMI provider can see the exact row before unpairing.
        $null = Get-PrivateRole $id
        $share = Get-UnpairedPublicShare $upstream
        if ($share) {
            if ($tm.TetheringOperationalState.ToString() -ne 'Off' -or $tm.ClientCount -ne 0) { throw 'Hotspot changed' }
            $share.DisableSharing()
            Start-Sleep -Seconds 3
        }
        $roles = @(Get-ShareRoles)
        if ($roles.Count) {
            if ($roles.Count -ne 1 -or (Get-StalePrivateId $roles $upstream) -ne $id -or
                (Get-UnpairedPublicShare $upstream)) { throw 'Unexpected sharing state' }
            $tm = Get-TetherManager $upstream
            if ($tm.TetheringOperationalState.ToString() -ne 'Off' -or $tm.ClientCount -ne 0) { throw 'Hotspot changed' }
            $row = Get-PrivateRole $id
            $row.IsIcsPrivate = $false
            [void]$row.Put()
            Start-Sleep -Seconds 2
        }
        if (@(Get-ShareRoles).Count) { throw 'Role still present' }
        Write-Output 'CLEARED'
    } finally {
        $tm = Get-TetherManager $upstream
        if ($tm.TetheringOperationalState.ToString() -eq 'Off') {
            Invoke-TetherOperation ($tm.StartTetheringAsync())
        }
        if ($tm.TetheringOperationalState.ToString() -ne 'On') { throw 'Hotspot did not start' }
        Write-Output 'ON'
    }
}
