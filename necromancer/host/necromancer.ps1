# Necromancer, the rescue stick: the Windows reporter (README, "Necromancer, the
# rescue stick"). The Windows twin of necromancer.py's read-only side, for a
# Windows host that may already be in trouble.
#
#   powershell -ExecutionPolicy Bypass -File necromancer.ps1        # stick in this PC
#   powershell -ExecutionPolicy Bypass -File necromancer.ps1 -Port COM5
#
# Or, leaving nothing on disk, piped from another machine / the stick's SD:
#   Get-Content necromancer.ps1 | powershell -NoProfile -Command -
#
# It only READS (CIM/WMI, Get-Service, Get-NetIPConfiguration, Get-WinEvent) and
# writes a report to the stick every 20 seconds. It installs nothing, starts or
# stops no service, writes nothing to this PC (unless you pass -LogFile), and
# stops when you press Ctrl-C or pull the stick. It cannot run rescue commands:
# there is no acting side here.
#
# To catch a failure while trying it out, keep a log:
#   powershell -ExecutionPolicy Bypass -File necromancer.ps1 -LogFile necromancer.log
# Every line also goes to the screen (stderr); a crash logs its stack trace and
# shows "reporter crashed" on the stick before it exits.
#
# UNTESTED ON WINDOWS. Built and parse-checked on Linux; the Windows facts still
# need a real run. PowerShell 5.1 (built into Windows 10/11) and .NET are enough;
# nothing to install. Needs System.IO.Ports, which Windows PowerShell ships.

[CmdletBinding()]
param(
    [string]$Port,
    [int]$IntervalSeconds = 20,
    [string]$LogFile,  # append timestamped lines and any crash here (off by default)
    [switch]$SelfTest  # print one report from fake facts and exit; for testing off Windows
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'

$script:Serial = $null  # set once the stick's port is open; Log() checks it

$Columns = 38
$TextLimit = 9000
$SectionLimit = 1800
$Secretish = '(?i)((?:pass(?:word|wd)?|token|secret|api[_-]?key|authorization)\S*?\s*[=:]\s*)("[^"]*"|\S+(?: \S+)?)'

function Log([string]$message) {
    $line = '{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $message
    [Console]::Error.WriteLine($line)
    if ($LogFile) { try { Add-Content -LiteralPath $LogFile -Value $line } catch { } }
    # Also keep it on the stick's SD card, which outlives this host and a reboot.
    if ($script:Serial -and $script:Serial.IsOpen) {
        try { $script:Serial.Write((@{ type = 'log'; host = $env:COMPUTERNAME; text = $line } | ConvertTo-Json -Compress) + "`n") } catch { }
    }
}

function Grade([double]$value, [double]$warn, [double]$bad) {
    if ($value -ge $bad) { return 'bad' }
    if ($value -ge $warn) { return 'warn' }
    return 'ok'
}

function Worst([string[]]$levels) {
    $rank = @{ ok = 0; warn = 1; bad = 2 }
    $worst = 'ok'
    foreach ($level in $levels) { if ($rank[$level] -gt $rank[$worst]) { $worst = $level } }
    return $worst
}

function Fitted([string]$text) {
    $plain = -join ($text.ToCharArray() | ForEach-Object { if ($_ -ge ' ' -and $_ -le '~') { $_ } else { '?' } })
    if ($plain.Length -le $Columns) { return $plain }
    return $plain.Substring(0, $Columns - 1) + '~'
}

function Mask([string]$text) {
    if ($null -eq $text) { return '' }
    return [regex]::Replace($text, $Secretish, '${1}<hidden>')
}

function Row([string]$text, [string]$level = 'ok', [string]$icon = '', [string]$short = '', [string]$mark = '', [int]$fill = -1) {
    @{ text = $text; level = $level; icon = $icon; short = $short; mark = $mark; fill = $fill }
}

# A row as the stick's narrow screen wants it: an icon in place of a word, the
# text without it, and a tick or cross at the end.
function ForScreen($row) {
    $shown = if ($row.short) { $row.short } else { $row.text }
    $out = @{ text = (Fitted $shown); level = $row.level; icon = $row.icon; mark = $row.mark }
    if ($row.fill -ge 0) { $out.fill = [math]::Max(0, [math]::Min(100, [int]$row.fill)) }  # gauge/sparkline
    $out
}

# -- Reading the host. Windows-only; untested. Each returns a page hashtable.

function HealthPage {
    $rows = @()
    $os = Get-CimInstance Win32_OperatingSystem
    $span = (Get-Date) - $os.LastBootUpTime
    $lasted = '{0}d {1}h {2}m' -f [int]$span.TotalDays, $span.Hours, $span.Minutes
    $rows += Row "up $lasted" (& { if ($span.TotalMinutes -lt 10) { 'warn' } else { 'ok' } }) 'clock' $lasted
    $load = (Get-CimInstance Win32_Processor | Measure-Object -Property LoadPercentage -Average).Average
    $rows += Row ("cpu {0:N0}%" -f $load) (Grade $load 80 95) 'chip' ("{0:N0}%" -f $load) '' ([int]$load)
    $usedPct = 100 * (1 - $os.FreePhysicalMemory / $os.TotalVisibleMemorySize)
    $rows += Row ("memory {0:N0}% used" -f $usedPct) (Grade $usedPct 88 96) 'memory' ("{0:N0}% used" -f $usedPct) '' ([int]$usedPct)
    $disk = Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$($env:SystemDrive)'"
    $fullPct = 100 * ($disk.Size - $disk.FreeSpace) / $disk.Size
    $free = '{0:N0} GB free' -f ($disk.FreeSpace / 1e9)
    $rows += Row ("disk $($env:SystemDrive) {0:N0}% full, $free" -f $fullPct) (Grade $fullPct 85 95) 'disk' ("{0:N0}%, $free" -f $fullPct) '' ([int]$fullPct)
    try {
        $zone = Get-CimInstance -Namespace 'root/wmi' MSAcpi_ThermalZoneTemperature -ErrorAction Stop | Select-Object -First 1
        if ($zone) {
            $celsius = ($zone.CurrentTemperature / 10) - 273.15
            $rows += Row ("hottest sensor {0:N0} C" -f $celsius) (Grade $celsius 78 88) 'heat' ("{0:N0} C" -f $celsius) '' ([int][math]::Min(100, $celsius))
        }
    } catch { }
    $battery = Get-CimInstance Win32_Battery -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($battery -and $battery.EstimatedChargeRemaining -ne $null) {
        $charge = [int]$battery.EstimatedChargeRemaining
        $onLine = $battery.BatteryStatus -eq 2
        $power = if ($onLine) { "battery $charge%, on power" } else { "battery $charge%, unplugged" }
        $rows += Row $power (& { if ($charge -lt 10 -and -not $onLine) { 'bad' } elseif ($charge -lt 25 -and -not $onLine) { 'warn' } else { 'ok' } }) 'power' "$charge%" '' $charge
    }
    @{ title = 'Health'; rows = $rows }
}

function ServicesPage {
    $rows = @()
    $watch = 'wuauserv', 'WinDefend', 'Dnscache', 'LanmanWorkstation', 'Dhcp'
    foreach ($name in $watch) {
        $service = Get-Service -Name $name -ErrorAction SilentlyContinue
        if ($service) {
            $running = $service.Status -eq 'Running'
            $rows += Row "$($service.Name): $($service.Status)" (& { if ($running) { 'ok' } else { 'warn' } }) '' $service.Name (& { if ($running) { 'yes' } else { 'no' } })
        }
    }
    $stopped = @(Get-CimInstance Win32_Service -Filter "StartMode='Auto' AND State='Stopped'" |
        Where-Object { $_.Name -notin $watch })
    $rows += Row ("{0} stopped auto services" -f $stopped.Count) (& { if ($stopped.Count) { 'warn' } else { 'ok' } }) '' '' (& { if ($stopped.Count) { 'no' } else { 'yes' } })
    $rows += ($stopped | Select-Object -First 4 | ForEach-Object { Row $_.Name 'warn' })
    @{ title = 'Services'; rows = $rows }
}

function NetworkPage {
    $rows = @()
    $addresses = @(Get-NetIPAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        Where-Object { $_.IPAddress -notlike '127.*' -and $_.IPAddress -notlike '169.254.*' } |
        Select-Object -First 3)
    if ($addresses) {
        foreach ($address in $addresses) {
            $icon = if ($address.InterfaceAlias -match 'Wi-?Fi|Wireless|WLAN') { 'wifi' }
                    elseif ($address.InterfaceAlias -match 'Ethernet|LAN') { 'cable' } else { '' }
            $rows += Row "$($address.InterfaceAlias) $($address.IPAddress)" 'ok' $icon $address.IPAddress
        }
    } else {
        $rows += Row 'no address' 'bad'
    }
    $config = Get-NetIPConfiguration -ErrorAction SilentlyContinue |
        Where-Object { $_.IPv4DefaultGateway } | Select-Object -First 1
    $gateway = if ($config) { $config.IPv4DefaultGateway.NextHop } else { $null }
    if ($gateway) {
        $answers = Test-Connection -ComputerName $gateway -Count 1 -Quiet -ErrorAction SilentlyContinue
        $rows += Row "gateway $gateway $(if ($answers) { 'answers' } else { 'is silent' })" (& { if ($answers) { 'ok' } else { 'bad' } }) 'router' $gateway (& { if ($answers) { 'yes' } else { 'no' } })
    } else {
        $rows += Row 'no default route' 'bad'
    }
    try {
        [System.Net.Dns]::GetHostEntry('deb.debian.org') | Out-Null
        $rows += Row 'DNS works' 'ok' 'globe' 'DNS' 'yes'
    } catch {
        $rows += Row 'DNS is failing' 'bad' 'globe' 'DNS' 'no'
    }
    @{ title = 'Network'; rows = $rows }
}

function ErrorLines {
    $boot = (Get-CimInstance Win32_OperatingSystem).LastBootUpTime
    try {
        $events = Get-WinEvent -FilterHashtable @{ LogName = 'System', 'Application'; Level = 1, 2; StartTime = $boot } -MaxEvents 60 -ErrorAction Stop
    } catch {
        return , @()  # nothing at error level since boot, or the log is unreadable
    }
    $seen = [System.Collections.Generic.HashSet[string]]::new()
    $lines = @()
    foreach ($event in $events) {
        $line = Mask (($event.Message -split "`r?`n")[0])
        if ($line -and $seen.Add($line)) { $lines += $line }
    }
    return , $lines
}

# -- The report, from gathered facts. Pure, so -SelfTest can exercise it.

function BuildReport($host_, $pages, $errorLines, $sections) {
    $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
    $errorPage = if ($errorLines.Count) {
        @{ title = 'Last errors'; rows = @($errorLines | ForEach-Object {
            $unit = $_ -replace '^Failed to start ', ''
            if ($unit -ne $_) { Row $_ 'warn' 'no' $unit } else { Row $_ 'warn' }
        }) }
    } else {
        @{ title = 'Last errors'; rows = @(Row 'none since boot' 'ok' '' '' 'yes') }
    }

    $level = Worst ($pages | ForEach-Object { Worst ($_.rows | ForEach-Object { $_.level }) })

    $textParts = @("$host_ at $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')")
    foreach ($page in $pages) {
        $pageLevel = Worst ($page.rows | ForEach-Object { $_.level })
        $textParts += "== $($page.title) ($pageLevel)`n" + (($page.rows | ForEach-Object { $_.text }) -join "`n")
    }
    $errorsText = if ($errorLines.Count) { $errorLines -join "`n" } else { 'none since boot' }
    $textParts += "== Last errors, newest first`n$errorsText"
    $text = ($textParts -join "`n`n")
    if ($text.Length -gt $TextLimit) { $text = $text.Substring(0, $TextLimit) }

    $screenPages = @()
    foreach ($page in (@($pages) + @($errorPage))) {
        $pageLevel = Worst ($page.rows | ForEach-Object { $_.level })
        $screenPages += @{ title = $page.title; level = $pageLevel; rows = @($page.rows | Select-Object -First 7 | ForEach-Object { ForScreen $_ }) }
    }

    @{
        type = 'report'; host = $host_; stamp = $stamp; nonce = ''
        level = $level; pages = $screenPages; text = $text; detail = $sections
    }
}

function DetailSections {
    $sections = @()
    $top = Get-Process | Sort-Object -Property WorkingSet64 -Descending | Select-Object -First 15 |
        ForEach-Object { '{0,8:N0} MB  {1}' -f ($_.WorkingSet64 / 1MB), $_.ProcessName }
    $sections += @{ title = 'Most memory'; text = ($top -join "`n") }
    $drives = Get-CimInstance Win32_LogicalDisk | ForEach-Object {
        '{0} {1,6:N0} GB free of {2,6:N0} GB' -f $_.DeviceID, ($_.FreeSpace / 1e9), ($_.Size / 1e9) }
    $sections += @{ title = 'Drives'; text = ($drives -join "`n") }
    $net = Get-NetIPConfiguration -ErrorAction SilentlyContinue | ForEach-Object {
        '{0}: {1}' -f $_.InterfaceAlias, (($_.IPv4Address.IPAddress) -join ', ') }
    $sections += @{ title = 'Addresses'; text = ($net -join "`n") }
    $servers = (Get-DnsClientServerAddress -AddressFamily IPv4 -ErrorAction SilentlyContinue |
        ForEach-Object { $_.ServerAddresses } | Select-Object -Unique) -join "`n"
    $sections += @{ title = 'Name servers'; text = $servers }
    foreach ($section in $sections) {
        $section.text = Mask $section.text
        if ($section.text.Length -gt $SectionLimit) { $section.text = $section.text.Substring(0, $SectionLimit) }
    }
    $sections
}

function FindPort {
    if ($Port) { return $Port }
    # The Espressif USB JTAG/serial is VID 303A.
    $match = Get-CimInstance Win32_PnPEntity -ErrorAction SilentlyContinue |
        Where-Object { $_.DeviceID -match 'VID_303A' -and $_.Name -match '\(COM\d+\)' } |
        Select-Object -First 1
    if ($match -and $match.Name -match '\((COM\d+)\)') { return $Matches[1] }
    $ports = [System.IO.Ports.SerialPort]::GetPortNames()
    if ($ports.Count -eq 1) { return $ports[0] }
    return $null
}

function SafePage([string]$title, [scriptblock]$builder) {
    try { & $builder }
    catch { @{ title = $title; rows = @(Row ("check failed: " + $_.Exception.Message) 'bad') } }
}

function SafeDetail {
    try { DetailSections } catch { @(@{ title = 'Detail'; text = "couldn't look: " + $_.Exception.Message }) }
}

function GatherReport {
    $pages = @((SafePage 'Health' { HealthPage }), (SafePage 'Services' { ServicesPage }), (SafePage 'Network' { NetworkPage }))
    BuildReport $env:COMPUTERNAME $pages (ErrorLines) (SafeDetail)
}

function SampleReport {
    # Fake facts, so the report shape can be checked off Windows.
    $pages = @(
        @{ title = 'Health'; rows = @(
            (Row 'up 1d 3h 14m' 'ok' 'clock' '1d 3h 14m'),
            (Row 'cpu 23%' 'ok' 'chip' '23%' '' 23),
            (Row 'memory 71% used' 'warn' 'memory' '71% used' '' 71),
            (Row 'disk C: 48% full, 238 GB free' 'ok' 'disk' '48%, 238 GB free' '' 48),
            (Row 'battery 64%, unplugged' 'ok' 'power' '64%' '' 64)) },
        @{ title = 'Services'; rows = @(
            (Row 'WinDefend: Running' 'ok' '' 'WinDefend' 'yes'),
            (Row '2 stopped auto services' 'warn' '' '' 'no')) },
        @{ title = 'Network'; rows = @(
            (Row 'Wi-Fi 192.168.1.50' 'ok' 'wifi' '192.168.1.50'),
            (Row 'gateway 192.168.1.1 answers' 'ok' 'router' '192.168.1.1' 'yes'),
            (Row 'DNS works' 'ok' 'globe' 'DNS' 'yes')) }
    )
    BuildReport 'WIFES-LAPTOP' $pages @('Failed to start Windows Update.', 'Disk error on \Device\Harddisk0.') (DetailSectionsSample)
}

function DetailSectionsSample {
    @(
        @{ title = 'Most memory'; text = "  512 MB  chrome`n  400 MB  Teams" },
        @{ title = 'Drives'; text = "C:    238 GB free of    476 GB" }
    )
}

# -- Send reports until Ctrl-C or the stick is pulled.

if ($SelfTest) {
    (SampleReport) | ConvertTo-Json -Depth 6 -Compress
    return
}

$portName = FindPort
if (-not $portName) {
    Log 'no rescue stick found: plug it in, or pass -Port COMx'
    exit 1
}

$serial = New-Object System.IO.Ports.SerialPort $portName, 115200
$serial.NewLine = "`n"
$serial.WriteTimeout = 5000
$serial.DtrEnable = $true  # the CDC port opens its data path on DTR
$code = 0
try {
    $serial.Open()
} catch {
    Log "couldn't open $portName (wrong port, or something else is using it): $($_.Exception.Message)"
    exit 1
}
$script:Serial = $serial  # Log() uses this to also write to the stick's card
Log "reporting on $portName, read-only; Ctrl-C to stop"
try {
    while ($true) {
        $report = GatherReport
        $serial.Write(($report | ConvertTo-Json -Depth 6 -Compress) + "`n")
        Log "sent report, level=$($report.level)"
        Start-Sleep -Seconds $IntervalSeconds
    }
} catch [System.IO.IOException] {
    Log "the stick is gone: $($_.Exception.Message)"  # unplugged mid-run; a clean stop
} catch [System.UnauthorizedAccessException] {
    Log "the stick is gone: $($_.Exception.Message)"
} catch {
    Log "reporter crashed: $($_.Exception.Message)"
    Log $_.ScriptStackTrace
    $code = 1
    # Show the failure on the stick too, if the port still takes it.
    try {
        if ($serial.IsOpen) {
            $crash = @{ type = 'report'; host = $env:COMPUTERNAME; stamp = (Get-Date -Format 'yyyyMMdd-HHmmss'); nonce = '';
                level = 'bad'; text = "reporter crashed:`n$($_.Exception.Message)"; detail = @();
                pages = @(@{ title = 'Reporter'; level = 'bad'; rows = @((ForScreen (Row 'reporter crashed' 'bad')), (ForScreen (Row $_.Exception.Message 'bad'))) }) }
            $serial.Write(($crash | ConvertTo-Json -Depth 6 -Compress) + "`n")
        }
    } catch { }
} finally {
    if ($serial.IsOpen) { $serial.Close() }
    $serial.Dispose()
}
exit $code
