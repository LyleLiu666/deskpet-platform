"""Frozen installed wrapper, used only to authenticate existing settings during upgrade/removal."""

MARKER = "# deskpet-quota-windows-v2-"
BOOT_PREFIX = "$ProgressPreference='SilentlyContinue';$null='deskpet-quota-windows-v2';$z=[Convert]::FromBase64String('"
BOOT_SUFFIX = "');$s=[IO.Compression.GzipStream]::new([IO.MemoryStream]::new($z),[IO.Compression.CompressionMode]::Decompress);iex (([IO.StreamReader]::new($s)).ReadToEnd())"


SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Console]::InputEncoding = [Text.UTF8Encoding]::new($false) } catch {}
function Decode([string]$value) {
    [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($value))
}
$meta = (Decode '__METADATA__') | ConvertFrom-Json
$captureArgs = Decode '__CAPTURE_ARGS__'
$previousArgs = Decode '__PREVIOUS_ARGS__'
$inputStream = [IO.MemoryStream]::new()
[Console]::OpenStandardInput().CopyTo($inputStream)
$data = $inputStream.ToArray()
$inputStream.Dispose()
function RunCommand([string]$exe, [string]$arguments, [byte[]]$bytes, [bool]$discard) {
    $info = [Diagnostics.ProcessStartInfo]::new()
    $info.FileName = $exe
    $info.Arguments = $arguments
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    if ($info.PSObject.Properties["StandardInputEncoding"]) {
        $info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    }
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $process = [Diagnostics.Process]::new()
    $process.StartInfo = $info
    try {
        if (!$process.Start()) { return -1 }
        $watch = [Diagnostics.Stopwatch]::StartNew()
        if ($discard) { $out = [IO.Stream]::Null; $err = [IO.Stream]::Null }
        else { $out = [Console]::OpenStandardOutput(); $err = [Console]::OpenStandardError() }
        $outTask = $process.StandardOutput.BaseStream.CopyToAsync($out)
        $errTask = $process.StandardError.BaseStream.CopyToAsync($err)
        try {
            $write = $process.StandardInput.BaseStream.WriteAsync($bytes, 0, $bytes.Length)
            if ($discard -and !$write.Wait(1500)) {
                $process.Kill(); $null = $process.WaitForExit(500); return -1
            }
            $null = $write.GetAwaiter().GetResult()
            $process.StandardInput.Close()
        } catch { try { $process.StandardInput.Close() } catch {} }
        if ($discard) {
            $remaining = 1500 - [int]$watch.ElapsedMilliseconds
            if ($remaining -le 0 -or !$process.WaitForExit($remaining)) {
                $process.Kill(); $null = $process.WaitForExit(500); return -1
            }
        }
        $process.WaitForExit()
        $null = $outTask.GetAwaiter().GetResult()
        $null = $errTask.GetAwaiter().GetResult()
        return $process.ExitCode
    } catch { return -1 }
    finally { $process.Dispose() }
}
$ignored = RunCommand $meta.executable $captureArgs $data $true
if ($null -ne $meta.original_command -and $meta.original_command.Length -gt 0) {
    $result = RunCommand ($meta.windows_shell[1]) $previousArgs $data $false
    if ($result -lt 0) { exit 1 }
    exit $result
}
exit 0
'''.lstrip()
