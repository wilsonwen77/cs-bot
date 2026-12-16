# Dry-run probe for the UT tunnel ownership policy.
#
# It classifies a fixed set of fake cloudflared processes with the real policy
# from scripts/ut-tunnel-process-filter.ps1 and prints JSON. It never queries
# Win32_Process and never stops anything, so it is safe to run anywhere.

param(
    [string]$ExpectedExecutable = "D:\cs-bot\bin\cloudflared-latest-windows-amd64.exe"
)

$ErrorActionPreference = "Stop"

. (Join-Path $PSScriptRoot "..\scripts\ut-tunnel-process-filter.ps1")

function New-FakeProcess {
    param(
        [int]$ProcessId,
        [string]$Name,
        [string]$ExecutablePath,
        [string]$CommandLine
    )
    return [pscustomobject]@{
        ProcessId = $ProcessId
        Name = $Name
        ExecutablePath = $ExecutablePath
        CommandLine = $CommandLine
    }
}

# UT tunnel, correct binary, UT markers in the command line.
$utExpected = New-FakeProcess -ProcessId 1001 `
    -Name "cloudflared-latest-windows-amd64.exe" `
    -ExecutablePath "D:\cs-bot\bin\cloudflared-latest-windows-amd64.exe" `
    -CommandLine "D:\cs-bot\bin\cloudflared-latest-windows-amd64.exe tunnel --protocol http2 --config C:\Users\Administrator\.cloudflared\ut-csbot-config.yml --metrics 127.0.0.1:20280 run ut-csbot"

# flagship-60b production news tunnel. Never in kill range.
$flagship60b = New-FakeProcess -ProcessId 1002 `
    -Name "cloudflared-60b.exe" `
    -ExecutablePath "D:\flagship-60b\bin\cloudflared-60b.exe" `
    -CommandLine "D:\flagship-60b\bin\cloudflared-60b.exe tunnel --config D:\flagship-60b\cf-config.yml --protocol http2 --logfile D:\flagship-60b\cloudflared-60b.log run flagship60b"

# The 2026-08-28 friendly-fire shape: another project on the shared legacy
# binary path, with no UT marker in the command line. UT must ignore it.
$foreignLegacyPath = New-FakeProcess -ProcessId 1003 `
    -Name "cloudflared.exe" `
    -ExecutablePath "C:\Users\Administrator\bin\cloudflared.exe" `
    -CommandLine "C:\Users\Administrator\bin\cloudflared.exe --config C:\Users\Administrator\.cloudflared\config.yml tunnel run"

# A real UT stray: UT markers, but started from the wrong binary.
$utStray = New-FakeProcess -ProcessId 1004 `
    -Name "cloudflared.exe" `
    -ExecutablePath "C:\Users\Administrator\bin\cloudflared.exe" `
    -CommandLine "C:\Users\Administrator\bin\cloudflared.exe tunnel --config C:\Users\Administrator\.cloudflared\ut-csbot-config.yml run ut-csbot"

function ConvertTo-Report {
    param([object[]]$Processes)
    $view = Get-UtTunnelProcessView -Processes $Processes -ExpectedExecutable $ExpectedExecutable
    return @{
        expected_count = [int]$view.expected_count
        legacy_count = [int]$view.legacy_count
        guarded_count = [int]$view.guarded_count
        foreign_count = [int]$view.foreign_count
        healthy = [bool]$view.healthy
        kill_pids = @(@($view.kill_targets) | ForEach-Object { [int]$_.ProcessId })
        restart_reason = $(if ($view.healthy) { $null } else { "process_mismatch" })
    }
}

$report = @{
    foreign_only = ConvertTo-Report -Processes @($utExpected, $flagship60b, $foreignLegacyPath)
    with_ut_stray = ConvertTo-Report -Processes @($utExpected, $flagship60b, $foreignLegacyPath, $utStray)
    ut_missing = ConvertTo-Report -Processes @($flagship60b, $foreignLegacyPath)
}

$report | ConvertTo-Json -Depth 6 -Compress
