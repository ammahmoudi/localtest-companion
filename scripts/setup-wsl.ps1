<#
.SYNOPSIS
Install Localtest Companion inside Ubuntu on WSL 2 (not on Windows itself).
.DESCRIPTION
Uses the selected distro's normal Linux user. If Ubuntu is missing, asks before
running the documented WSL installer and does not launch or restart Windows.
No app, command bridge, or browser sharing is started by default.
.EXAMPLE
.\scripts\setup-wsl.ps1 -Distribution Ubuntu
.EXAMPLE
.\scripts\setup-wsl.ps1 -CoderUrl https://coder.example.org -Name myapp -Workspace dev -Remote /home/coder/myapp -SshHost dev.coder
#>
[CmdletBinding(PositionalBinding = $false)]
param(
    [string] $Distribution = 'Ubuntu',
    [string] $CoderUrl,
    [string] $Name,
    [string] $Workspace,
    [string] $Remote,
    [string] $SshHost,
    [string] $Local,
    [string] $Port,
    [string] $Url,
    [string] $SetupCommand,
    [string] $StartCommand,
    [string] $StopCommand,
    [string[]] $Ignore,
    [switch] $RestartOnChange,
    [switch] $Start,
    [switch] $Help
)

$ErrorActionPreference = 'Stop'
if ($Help) {
    @'
Usage: .\scripts\setup-wsl.ps1 [options]

  -Distribution NAME          Installed Ubuntu distro or Ubuntu catalog name
                              (default: Ubuntu)
  -CoderUrl URL               Optional trusted HTTPS Coder deployment; use Linux
                              Coder CLI/log-in and configure SSH in that distro
  -Name NAME -Workspace NAME -Remote PATH -SshHost SSH_HOST
                              Supply all four to verify the source over SSH and
                              register a profile (default: no profile)
  -Local PATH                 New/empty Ubuntu mirror (default: ~/localtest/NAME)
  -Port PORT                  App port (default: next free profile port)
  -Url URL                    Preview URL (default: http://localhost:PORT)
  -SetupCommand COMMAND       Trusted local setup command
  -StartCommand COMMAND       Trusted foreground command (default: detect Node)
  -StopCommand COMMAND        Trusted local cleanup command
  -Ignore PATTERN[,PATTERN]    Additional sync ignores
  -RestartOnChange            Restart the app when synced files change
  -Start                      Start/restart the registered profile now
  -Help                       Show this help and exit

Existing WSL 2 does not require Windows administrator privileges. Missing WSL
may require administrator approval or a restart; the script never elevates,
restarts Windows, converts a distro, or terminates a running distro for you.
Finish Ubuntu's first login before running this setup. Select app-specific
runtimes separately (run setup-ubuntu.sh from the prepared Ubuntu shell if
its PATH differs). Install the broker separately inside the Coder workspace.
'@
    exit 0
}

if (-not $Distribution.Trim() -or $Distribution -ne $Distribution.Trim() -or $Distribution -match '^[-*]|[\p{Cc}"]') {
    throw 'Specify an exact Ubuntu distribution name from wsl.exe --list --verbose.'
}
$projectOptions = 'Name', 'Workspace', 'Remote', 'SshHost', 'Local', 'Port', 'Url', 'SetupCommand', 'StartCommand', 'StopCommand', 'Ignore'
if (($projectOptions | Where-Object { $PSBoundParameters.ContainsKey($_) }) -or $Start -or $RestartOnChange) {
    if (-not ($Name -and $Workspace -and $Remote -and $SshHost)) {
        throw 'Project setup requires -Name, -Workspace, -Remote, and -SshHost together. See -Help.'
    }
}
$ubuntuScript = Join-Path $PSScriptRoot 'setup-ubuntu.sh'
if (-not (Test-Path -LiteralPath $ubuntuScript -PathType Leaf)) {
    throw 'Keep setup-ubuntu.sh next to setup-wsl.ps1 and the bundled companion/ directory beside scripts/.'
}

# Sysnative is available from 32-bit Windows PowerShell. A normal 64-bit shell
# finds the inbox launcher or the WSL executable/alias on PATH.
$wsl = Join-Path $env:SystemRoot 'Sysnative\wsl.exe'
if (-not (Test-Path -LiteralPath $wsl -PathType Leaf)) {
    $wsl = (Get-Command wsl.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1).Source
}
if (-not $wsl) {
    throw 'wsl.exe not found. Install WSL on a supported Windows release: https://learn.microsoft.com/windows/wsl/install. Then rerun setup in a normal PowerShell.'
}

function Invoke-Wsl {
    param([string[]] $ArgumentList, [switch] $Capture)

    $info = New-Object System.Diagnostics.ProcessStartInfo
    $info.FileName = $wsl
    $info.UseShellExecute = $false
    # Windows PowerShell 5.1's native invocation loses embedded quotes and
    # empty args. Quote for CommandLineToArgvW, which wsl --exec uses for argv.
    # Leave plain arguments alone; WSL's own flags must not be quoted.
    $info.Arguments = ($ArgumentList | ForEach-Object {
        if ($_ -eq '' -or $_ -match '[\s"]') {
            '"' + ($_ -replace '(\\*)"', '$1$1\"' -replace '(\\+)$', '$1$1') + '"'
        } else {
            $_
        }
    }) -join ' '
    $info.EnvironmentVariables['WSL_UTF8'] = '1'
    $info.RedirectStandardOutput = $Capture
    $info.RedirectStandardError = $Capture
    $process = [Diagnostics.Process]::Start($info)
    try {
        if (-not $Capture) {
            # Keep the console attached for sudo, Coder login, and host-key prompts.
            $process.WaitForExit()
            return $process.ExitCode
        }
        $output = New-Object IO.MemoryStream
        $errors = New-Object IO.MemoryStream
        try {
            $pendingOutput = $process.StandardOutput.BaseStream.CopyToAsync($output)
            $pendingErrors = $process.StandardError.BaseStream.CopyToAsync($errors)
            $null = $pendingOutput.GetAwaiter().GetResult()
            $null = $pendingErrors.GetAwaiter().GetResult()
            $process.WaitForExit()
            [pscustomobject]@{
                Code = $process.ExitCode
                Text = Convert-WslText ($output.ToArray())
                Errors = Convert-WslText ($errors.ToArray())
            }
        } finally {
            $output.Dispose()
            $errors.Dispose()
        }
    } finally {
        $process.Dispose()
    }
}

function Convert-WslText([byte[]] $Bytes) {
    # Older builds output UTF-16LE to pipes, sometimes without a BOM.
    if ($Bytes -contains 0 -or ($Bytes.Length -ge 2 -and $Bytes[0] -eq 255 -and $Bytes[1] -eq 254)) {
        return [Text.Encoding]::Unicode.GetString($Bytes).TrimStart([char]0xfeff)
    }
    [Text.Encoding]::UTF8.GetString($Bytes).TrimStart([char]0xfeff)
}

$distroLiteral = "'" + $Distribution.Replace("'", "''") + "'"
$firstLogin = "wsl.exe --distribution $distroLiteral"

function Show-FirstLogin {
    Write-Host 'If Windows requests a restart, save your work and restart manually.'
    Write-Host "In normal PowerShell, launch Ubuntu with $firstLogin and complete first login as a normal Linux user."
    Write-Host 'If Ubuntu is not yet registered, launch its app from the Windows Start menu to complete first login.'
    Write-Host 'Then rerun this script with the same options. No Linux setup was attempted.'
}

$list = Invoke-Wsl -ArgumentList @('--list', '--quiet', '--all') -Capture
$installed = $list.Code -eq 0 -and (($list.Text -split '\r?\n' | ForEach-Object { $_.Trim() }) -contains $Distribution)
if (-not $installed) {
    if ($Distribution -notmatch '^Ubuntu(?:-[A-Za-z0-9._-]+)?$') {
        throw 'Only Ubuntu catalog distributions can be installed. Run wsl.exe --list --online, or select an existing Ubuntu distribution with -Distribution.'
    }
    if ($list.Code -ne 0) {
        Write-Warning "WSL could not list distributions ($($list.Code)). $($list.Errors.Trim()) $($list.Text.Trim())"
    }
    $installCommand = "wsl.exe --install -d $distroLiteral --no-launch"
    Write-Host "To install the selected Ubuntu distribution: $installCommand"
    $consent = Read-Host 'Run this Windows installation command now? [y/N]'
    if ($consent -notmatch '^(y|yes)$') {
        Show-FirstLogin
        throw 'WSL installation was not run. Run the command shown above when ready.'
    }
    $code = Invoke-Wsl -ArgumentList @('--install', '-d', $Distribution, '--no-launch')
    if ($code -ne 0) {
        Write-Warning "WSL install returned $code. If Windows requests administrator approval, open PowerShell as Administrator and run: $installCommand"
        Write-Warning 'Check the WSL error above first; wsl.exe --list --online lists official distro names.'
    }
    Show-FirstLogin
    exit $code
}

$versions = Invoke-Wsl -ArgumentList @('--list', '--verbose', '--all') -Capture
# Match the chosen name exactly, not a prefix of e.g. Ubuntu-24.04 or another distro.
$pattern = '(?im)^[ \t]*\*?[ \t]*' + [regex]::Escape($Distribution) + '[ \t]+(\S+)[ \t]+(\d+)[ \t]*\r?$'
$row = [regex]::Match($versions.Text, $pattern)
if ($versions.Code -ne 0 -or -not $row.Success) {
    throw "Could not verify the WSL version of $distroLiteral. Check wsl.exe --list --verbose and wsl.exe --update, then rerun. $($versions.Errors.Trim())"
}
if ($row.Groups[2].Value -ne '2') {
    throw "$distroLiteral is not WSL 2. Back up the distro, then convert it with wsl.exe --set-version $distroLiteral 2 and rerun."
}
if ($row.Groups[1].Value -notin 'Running', 'Stopped') {
    throw "$distroLiteral is $($row.Groups[1].Value). Wait for the operation or first login to finish, then rerun. First login: $firstLogin"
}

$optionNames = [ordered]@{
    CoderUrl = '--coder-url'; Name = '--name'; Workspace = '--workspace'; Remote = '--remote'; SshHost = '--host'
    Local = '--local'; Port = '--port'; Url = '--url'; SetupCommand = '--setup-command'
    StartCommand = '--start-command'; StopCommand = '--stop-command'
}
$ubuntuArgs = @(
    foreach ($key in $optionNames.Keys) {
        if ($PSBoundParameters.ContainsKey($key)) { $optionNames[$key]; $PSBoundParameters[$key] }
    }
    foreach ($pattern in $Ignore) { '--ignore'; $pattern }
    if ($RestartOnChange) { '--restart-on-change' }
    if ($Start) { '--start' }
)
# Only this fixed launcher is shell code. The Windows path and Ubuntu options
# arrive as separate arguments; adjust CRLF for a Windows checkout of the script.
$launcher = @'
set -e
script=$(wslpath -a -u "$1")
shift
if [[ ! -r $script ]]; then
    printf '%s\n' 'Cannot access the setup files from WSL. Extract them to a Windows drive mounted in Ubuntu, then rerun.' >&2
    exit 1
fi
exec /bin/bash -c "$(sed 's/\r$//' "$script")" "$script" "$@"
'@
$launcher = $launcher -replace '\r\n', "`n"
$code = Invoke-Wsl -ArgumentList (@('--distribution', $Distribution, '--cd', '~', '--exec', '/bin/bash', '-c', $launcher, 'localtest-setup', $ubuntuScript) + $ubuntuArgs)
if ($code -ne 0) {
    Write-Warning "Ubuntu setup did not finish. Follow the message above; open the selected distro with $firstLogin and rerun setup when ready."
}
exit $code
