#Requires -Version 5.1
#Requires -PSEdition Desktop
# Run in 64-bit Windows PowerShell. A temporary wsl.exe captures the calls.
$ErrorActionPreference = 'Stop'
if (-not [Environment]::Is64BitProcess) { throw 'Use 64-bit Windows PowerShell.' }
$setup = Join-Path $PSScriptRoot 'setup-wsl.ps1'
$fixture = Join-Path ([IO.Path]::GetTempPath()) ('localtest-wsl-' + [Guid]::NewGuid())
$null = New-Item -ItemType Directory -Path $fixture
$oldPath = $env:PATH
try {
    Add-Type -OutputAssembly (Join-Path $fixture 'wsl.exe') -OutputType ConsoleApplication -TypeDefinition @'
using System;
using System.IO;
using System.Text;

public static class WslFixture {
    public static int Main(string[] args) {
        string name = "Dev " + '\u00e9';
        string version = Environment.GetEnvironmentVariable("LOCALTEST_WSL_FIXTURE_VERSION");
        string basePath = Environment.GetEnvironmentVariable("LOCALTEST_WSL_FIXTURE");
        File.AppendAllText(Path.Combine(basePath, "calls"), args[0] + "\n");
        // WSL parses its own flags before applying CommandLineToArgvW to --exec argv.
        if (Environment.CommandLine.Contains(" \"" + args[0] + "\"")) return 127;
        if (args[0] == "--list") {
            string text = args[1] == "--quiet" ? "Ubuntu-24.04\r\n" + name + "\r\n"
                : "  NAME            STATE     VERSION\r\n* Ubuntu-24.04    Running   2\r\n  " + name + "           Stopped   " + version + "\r\n";
            byte[] bytes = Encoding.Unicode.GetBytes(text);
            Console.OpenStandardOutput().Write(bytes, 0, bytes.Length);
        } else {
            File.WriteAllLines(Path.Combine(basePath, "args"), args);
        }
        return 0;
    }
}
'@
    $env:PATH = "$fixture;$oldPath"
    $env:LOCALTEST_WSL_FIXTURE = $fixture
    $env:LOCALTEST_WSL_FIXTURE_VERSION = '1'
    $distro = 'Dev ' + [char]0x00e9
    try {
        & $setup -Distribution $distro
        throw 'Expected to reject WSL 1.'
    } catch {
        if ($_.Exception.Message -notlike '*--set-version*2*') { throw }
    }
    if (Test-Path (Join-Path $fixture 'args')) { throw 'WSL 1 must not be launched or modified.' }

    $env:LOCALTEST_WSL_FIXTURE_VERSION = '2'
    $command = 'printf "%s\n" "$PORT" "C:\some path\\"'
    & $setup -Distribution $distro -Name sample -Workspace workspace -Remote "/home/coder/app's source" `
        -SshHost workspace.coder -StartCommand $command -Ignore 'local state', 'second pattern' -Start
    if ($LASTEXITCODE -ne 0) { throw 'Existing WSL 2 bootstrap failed.' }
    $received = Get-Content -Encoding UTF8 (Join-Path $fixture 'args')
    $expected = @('--distribution', $distro, '--cd', '~', '--exec', '/bin/bash', '-c',
        'localtest-setup', (Join-Path $PSScriptRoot 'setup-ubuntu.sh'), '--name', 'sample', '--workspace', 'workspace',
        '--remote', "/home/coder/app's source", '--host', 'workspace.coder', '--start-command', $command,
        '--ignore', 'local state', '--ignore', 'second pattern', '--start')
    # The static launcher spans multiple lines in the fixture log. Its argv
    # boundaries are exercised by the other arguments immediately around it.
    $received = $received[0..6] + $received[[array]::IndexOf($received, 'localtest-setup')..($received.Length - 1)]
    if (($received -join "`n") -cne ($expected -join "`n")) { throw 'WSL launcher did not preserve the distro and option arguments.' }

    function Read-Host { 'y' }
    $result = & $setup -Distribution Ubuntu 6>&1
    if ($LASTEXITCODE -ne 0 -or ($result -join "`n") -notlike '*complete first login*') { throw 'Missing-distro setup must stop for first login.' }
    $received = Get-Content -Encoding UTF8 (Join-Path $fixture 'args')
    if (($received -join ' ') -ne '--install -d Ubuntu --no-launch') { throw 'Missing Ubuntu should be installed without launching it.' }
    $calls = Get-Content (Join-Path $fixture 'calls')
    if (($calls -join ' ') -ne '--list --list --list --list --distribution --list --install') { throw 'Unexpected WSL operation.' }
    Write-Output 'Windows bootstrap tests passed.'
} finally {
    $env:PATH = $oldPath
    Remove-Item Env:LOCALTEST_WSL_FIXTURE, Env:LOCALTEST_WSL_FIXTURE_VERSION -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $fixture -Recurse -Force
}
