<# : ---- batch part (cmd reads this; PowerShell sees a comment) --------------------------
@echo off
setlocal
rem  THE one file for the light barrier (see README.md). Double-click it before every session.
rem    1. checks whether this PC is set up (IP, routing, firewall, pylsl) - no admin needed
rem    2. only if something is missing: asks for admin rights (UAC) once and sets it up
rem    3. starts the monitor: LSL marker stream "LightBarrier" + backup CSV in logs\
rem  Options:
rem    start_lightbarrier.bat setup     -> force the setup (e.g. other adapter / new PC)
rem    start_lightbarrier.bat undo      -> set the cable adapter back to automatic (DHCP)
rem    start_lightbarrier.bat --events  -> other options are passed on to lightbarrier.py
set "LB_DIR=%~dp0"
set "LB_ARGS=%*"
set "LB_ELEV=%~1"
net session >nul 2>&1 && goto :run
rem ---- not admin: setup/undo need admin right away, a normal start only if the check fails
if /i "%~1"=="setup" goto :elevate
if /i "%~1"=="undo" goto :elevate
powershell -NoProfile -ExecutionPolicy Bypass -Command "iex ([IO.File]::ReadAllText('%~f0'))"
if "%errorlevel%"=="2" (
    set "LB_ELEV=setup"
    goto :elevate
)
echo.
pause
exit /b
:elevate
powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -ArgumentList '%LB_ELEV%' -Verb RunAs" || (echo Admin rights are needed for the setup. & pause)
exit /b
:run
powershell -NoProfile -ExecutionPolicy Bypass -Command "iex ([IO.File]::ReadAllText('%~f0'))"
echo.
pause
exit /b
#>
# ---- PowerShell part ------------------------------------------------------------------
# Values of the light barrier unit (change here for another unit; see README.md)
$PcIp     = '192.168.1.102'   # target IP built into the board's firmware
$Prefix   = 24                # = 255.255.255.0
$BoardIp  = '192.168.1.204'
$Port     = 1204
$RuleName = "Light barrier UDP $Port"
$Metric   = 500               # cable adapter metric: everything except the board -> Wi-Fi

$ErrorActionPreference = 'Stop'
$dir    = $env:LB_DIR
$script = Join-Path $dir 'lightbarrier.py'
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

# first argument "setup" / "undo" = mode, everything else goes to lightbarrier.py
$argv  = @("$env:LB_ARGS" -split '\s+' | Where-Object { $_ })
$mode  = ''
if ($argv.Count -gt 0 -and $argv[0] -match '^(setup|undo)$') {
    $mode = $argv[0].ToLower()
    $argv = @($argv | Select-Object -Skip 1)
}

function Say($text, $color = 'Gray') { Write-Host $text -ForegroundColor $color }
function Step($text) { Write-Host ''; Write-Host "== $text" -ForegroundColor Cyan }

function Clear-IPv4($idx) {
    # Windows keeps addresses/routes in an active and a persistent (saved) store; an
    # adapter without link only has the saved copy. Clear both.
    foreach ($store in 'ActiveStore', 'PersistentStore') {
        Get-NetIPAddress -InterfaceIndex $idx -AddressFamily IPv4 -PolicyStore $store -ErrorAction SilentlyContinue |
            Remove-NetIPAddress -Confirm:$false -ErrorAction SilentlyContinue
        Get-NetRoute -InterfaceIndex $idx -DestinationPrefix '0.0.0.0/0' -PolicyStore $store -ErrorAction SilentlyContinue |
            Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
        Get-NetRoute -DestinationPrefix "$BoardIp/32" -PolicyStore $store -ErrorAction SilentlyContinue |
            Remove-NetRoute -Confirm:$false -ErrorAction SilentlyContinue
    }
}

function Find-Python {
    # real python.exe (not the Microsoft Store stub in WindowsApps), version >= 3.9
    foreach ($cand in @('python', 'py')) {
        $cmd = Get-Command $cand -ErrorAction SilentlyContinue
        if (-not $cmd -or $cmd.Source -match 'WindowsApps') { continue }
        $ErrorActionPreference = 'Continue'
        $ver = (& $cmd.Source -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null)
        $ErrorActionPreference = 'Stop'
        if ($ver -and [version]$ver -ge [version]'3.9') { return $cmd.Source }
    }
    return $null
}

function Test-Pylsl {
    $ErrorActionPreference = 'Continue'
    & $py -c "import pylsl" *> $null
    $ok = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = 'Stop'
    return $ok
}

function Get-PythonBlockRules {
    # A dismissed Windows firewall prompt leaves "block" rules for python.exe; block beats allow.
    @(Get-NetFirewallApplicationFilter -ErrorAction SilentlyContinue |
        Where-Object { $_.Program -match 'python' } |
        Get-NetFirewallRule -ErrorAction SilentlyContinue |
        Where-Object { $_.Direction -eq 'Inbound' -and $_.Action -eq 'Block' -and $_.Enabled -eq 'True' })
}

function Get-CableIndex {
    # adapter that carries $PcIp (active store; saved store if the cable has no link)
    $a = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $PcIp -ErrorAction SilentlyContinue)
    if (-not $a) {
        $a = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $PcIp -PolicyStore PersistentStore -ErrorAction SilentlyContinue)
    }
    if ($a) { return $a[0].InterfaceIndex }
    return $null
}

function Get-SetupProblems {
    # Read-only check, works without admin rights. Returns a list of what is missing.
    $p = @()
    $idx = Get-CableIndex
    if ($null -eq $idx) {
        $p += "no network adapter has the IP $PcIp"
    } else {
        $ipif = Get-NetIPInterface -InterfaceIndex $idx -AddressFamily IPv4 -ErrorAction SilentlyContinue
        if (-not $ipif -or $ipif.InterfaceMetric -ne $Metric) { $p += "routing: cable adapter metric is not $Metric" }
        $r = @(Get-NetRoute -InterfaceIndex $idx -DestinationPrefix "$BoardIp/32" -ErrorAction SilentlyContinue)
        if (-not $r) {
            $r = @(Get-NetRoute -InterfaceIndex $idx -DestinationPrefix "$BoardIp/32" -PolicyStore PersistentStore -ErrorAction SilentlyContinue)
        }
        if (-not $r) { $p += "routing: no route $BoardIp/32 via the cable adapter" }
    }
    $fw = @(Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Where-Object { $_.Enabled -eq 'True' })
    if (-not $fw) { $p += "firewall rule '$RuleName' missing" }
    if ((Get-PythonBlockRules).Count -gt 0) { $p += 'firewall: a rule blocks Python from receiving' }
    if (-not (Test-Pylsl)) { $p += 'Python package pylsl not installed' }
    return ,$p
}

function Select-Adapter {
    Step 'Network adapter'
    $all = @(Get-NetAdapter -Physical -ErrorAction SilentlyContinue |
             Where-Object { $_.MediaType -eq '802.3' -and
                            $_.InterfaceDescription -notmatch 'Bluetooth|Wireless|Wi-?Fi|WLAN|Virtual|VPN' } |
             Sort-Object ifIndex)
    if ($all.Count -eq 0) {
        Say 'No wired (Ethernet) adapter found. Plug in the cable / USB-Ethernet adapter and run again.' 'Red'
        exit 1
    }
    $all | Format-Table ifIndex, Name, InterfaceDescription, Status, LinkSpeed -AutoSize | Out-String | Write-Host
    # default: the adapter that already has the IP, else the only wired one with link
    $default = Get-CableIndex
    if (-not ($all | Where-Object { $_.ifIndex -eq $default })) { $default = $null }
    $up = @($all | Where-Object { $_.Status -eq 'Up' })
    if (-not $default -and $up.Count -eq 1) { $default = $up[0].ifIndex }
    if ($up.Count -eq 0) {
        Say 'No wired adapter has a link (Status Up). Is the cable plugged in and the barrier powered?' 'Yellow'
        Say 'You can still configure the adapter now; it takes effect once the link is up.' 'Yellow'
    }
    $prompt = 'ifIndex of the adapter the light barrier cable is plugged into'
    if ($default) { $prompt += " [Enter = $default]" }
    $ans = Read-Host $prompt
    if ([string]::IsNullOrWhiteSpace($ans)) { $ans = $default }
    $ad = $all | Where-Object { [string]$_.ifIndex -eq [string]$ans }
    if (-not $ad) { Say "No adapter with ifIndex '$ans'. Nothing changed." 'Red'; exit 1 }
    Say "Using: $($ad.Name)  ($($ad.InterfaceDescription))" 'Green'
    return $ad
}

function Invoke-Setup {
    $ad = Select-Adapter
    $i  = $ad.ifIndex

    # ---- static IP
    Step "Setting $($ad.Name) to $PcIp/$Prefix (no gateway)"
    $elsewhere = @(Get-NetIPAddress -AddressFamily IPv4 -IPAddress $PcIp -ErrorAction SilentlyContinue |
                   Where-Object { $_.InterfaceIndex -ne $i })
    foreach ($e in $elsewhere) {
        $a = Read-Host "$PcIp is also set on '$($e.InterfaceAlias)'. Remove it there? [Y/n]"
        if ($a -notmatch '^[nN]') {
            Remove-NetIPAddress -InterfaceIndex $e.InterfaceIndex -IPAddress $PcIp -Confirm:$false
            Say "  removed from $($e.InterfaceAlias)"
        }
    }
    Set-NetIPInterface -InterfaceIndex $i -AddressFamily IPv4 -Dhcp Disabled
    Clear-IPv4 $i
    try {
        New-NetIPAddress -InterfaceIndex $i -IPAddress $PcIp -PrefixLength $Prefix | Out-Null
    } catch {
        $have = Get-NetIPAddress -InterfaceIndex $i -IPAddress $PcIp -PolicyStore PersistentStore -ErrorAction SilentlyContinue
        if (-not $have) { Say "  Could not set the IP: $($_.Exception.Message)" 'Red'; exit 1 }
    }
    Say "  $($ad.Name): $PcIp/$Prefix" 'Green'

    # ---- routing: cable only for the board
    # If Wi-Fi (LSL devices) is also on 192.168.1.x, Windows has two routes for that net and
    # takes the one with the lower metric, which depends on link speed (can even change during
    # a session). Make it fixed: the board always via the cable (/32 host route), everything
    # else in 192.168.1.x (and LSL multicast/broadcast discovery) via the other adapter.
    Step "Routing: $BoardIp via $($ad.Name), rest of the network via the other adapters"
    Set-NetIPInterface -InterfaceIndex $i -AddressFamily IPv4 -InterfaceMetric $Metric
    try {
        New-NetRoute -InterfaceIndex $i -DestinationPrefix "$BoardIp/32" -NextHop '0.0.0.0' -RouteMetric 0 | Out-Null
    } catch {  # adapter without link: store the route for later
        New-NetRoute -InterfaceIndex $i -DestinationPrefix "$BoardIp/32" -NextHop '0.0.0.0' -RouteMetric 0 `
            -PolicyStore PersistentStore -ErrorAction SilentlyContinue | Out-Null
    }
    Say "  host route $BoardIp/32 -> $($ad.Name), interface metric $Metric" 'Green'

    # ---- firewall
    Step "Firewall: allow inbound UDP $Port"
    Get-NetFirewallRule -DisplayName $RuleName -ErrorAction SilentlyContinue | Remove-NetFirewallRule
    New-NetFirewallRule -DisplayName $RuleName -Direction Inbound -Protocol UDP -LocalPort $Port `
        -Action Allow -Profile Any | Out-Null
    Say "  rule '$RuleName' added" 'Green'
    foreach ($b in Get-PythonBlockRules) {
        Disable-NetFirewallRule -Name $b.Name
        Say "  disabled blocking rule '$($b.DisplayName)' (it blocked Python from receiving)" 'Yellow'
    }

    # ---- pylsl (needed for the LSL markers)
    Step 'Python package pylsl'
    if (Test-Pylsl) {
        Say '  installed' 'Green'
    } else {
        $ErrorActionPreference = 'Continue'
        & $py -m pip install --upgrade pylsl
        $ErrorActionPreference = 'Stop'
        if (Test-Pylsl) { Say '  installed' 'Green' } else { Say '  installation failed (internet?)' 'Red' }
    }

    # ---- ping
    Step "Ping $BoardIp"
    $reached = $false
    for ($k = 0; $k -lt 5 -and -not $reached; $k++) {  # a fresh IP needs a few seconds
        Start-Sleep -Seconds 2
        $reached = Test-Connection -ComputerName $BoardIp -Count 1 -Quiet -ErrorAction SilentlyContinue
    }
    if ($reached) { Say '  board answers' 'Green' }
    else { Say '  no answer. Cable plugged into this adapter? Barrier powered? (Link may take a few seconds.)' 'Yellow' }
}

function Invoke-Undo {
    $ad = Select-Adapter
    $i  = $ad.ifIndex
    Step 'Setting adapter back to automatic (DHCP, automatic metric)'
    Clear-IPv4 $i
    Set-NetIPInterface -InterfaceIndex $i -AddressFamily IPv4 -Dhcp Enabled -AutomaticMetric Enabled
    Set-DnsClientServerAddress -InterfaceIndex $i -ResetServerAddresses
    Say "Done. $($ad.Name) gets its address automatically again (firewall rule '$RuleName' kept)." 'Green'
}

function Show-Status {
    # information only, never blocks the start
    $idx = Get-CableIndex
    if ($null -ne $idx) {
        $ad = Get-NetAdapter -InterfaceIndex $idx -ErrorAction SilentlyContinue
        if ($ad -and $ad.Status -ne 'Up') {
            Say "  '$($ad.Name)' has no link: plug in the cable / power the barrier (the monitor keeps waiting)." 'Yellow'
        }
        $net = ($PcIp -split '\.')[0..2] -join '.'
        $others = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
                    Where-Object { $_.InterfaceIndex -ne $idx -and $_.IPAddress -like "$net.*" })
        foreach ($c in $others) {
            Say "  '$($c.InterfaceAlias)' is also on $net.x ($($c.IPAddress)): OK, routing handles it (LSL over Wi-Fi)." 'Green'
        }
    }
}

# ==== main =================================================================================
Say "Light barrier  (PC $PcIp, board $BoardIp, UDP $Port)" 'White'

$py = Find-Python
if (-not $py) {
    Say 'Python 3.9+ not found. Install it from python.org (tick "Add python.exe to PATH"), then run this again.' 'Red'
    exit 1
}
if (-not (Test-Path $script)) {
    Say "lightbarrier.py not found next to this file ($dir). Copy the whole folder." 'Red'
    exit 1
}

if ($mode -eq 'undo') {
    if (-not $isAdmin) { exit 2 }
    Invoke-Undo
    exit 0
}

Step 'Checking the setup of this PC'
$problems = Get-SetupProblems
if ($problems.Count -eq 0 -and $mode -ne 'setup') {
    Say '  OK (IP, routing, firewall, pylsl): skipping setup' 'Green'
} else {
    foreach ($x in $problems) { Say "  - $x" 'Yellow' }
    if (-not $isAdmin) {
        Say 'Setup needed: confirm the Windows admin prompt (once; afterwards no admin needed).' 'Yellow'
        exit 2   # the batch part restarts this file with admin rights
    }
    Invoke-Setup
    $problems = Get-SetupProblems
    if ($problems.Count -eq 0) { Say ''; Say 'Setup complete.' 'Green' }
    foreach ($x in $problems) { Say "  still: $x" 'Red' }
}
Show-Status

Step 'Light barrier monitor (Ctrl+C to stop)'
$csv = Join-Path $dir ("logs\lightbarrier_{0:yyyyMMdd_HHmmss}.csv" -f (Get-Date))
$ErrorActionPreference = 'Continue'
& $py $script --lsl --csv $csv @argv
