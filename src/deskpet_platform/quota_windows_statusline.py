"""Build a reversible Windows status-line wrapper without storing its input on disk."""
import base64
import gzip
import io
import json
import subprocess

from . import _quota_windows_statusline_v2 as v2
from .quota_capture import MAX_INPUT_BYTES

PREFIX = "powershell.exe -NoProfile -NonInteractive -EncodedCommand "
MARKER = "# deskpet-quota-windows-v3-"
BOOT_PREFIX = "$ProgressPreference='SilentlyContinue';$null='deskpet-quota-windows-v3';$z=[Convert]::FromBase64String('"
BOOT_SUFFIX = "');$s=[IO.Compression.GzipStream]::new([IO.MemoryStream]::new($z),[IO.Compression.CompressionMode]::Decompress);. ([ScriptBlock]::Create(([IO.StreamReader]::new($s)).ReadToEnd()))"


# This script is embedded in the Agent's setting. It can still forward input
# to the original command if the DeskPet Python environment is removed.
# The watchdog has no handles to the Agent's output. Its input is handed over
# before detaching so it can kill and reap even a collector that never reads.
# Windows communicate() writes stdin synchronously. The timer must be able to
# kill the collector even while that write is blocked on a full pipe.
WATCHDOG = """import subprocess, sys, threading
data = sys.stdin.buffer.read()
with subprocess.Popen([sys.executable, '-m', 'deskpet_platform.quota_capture', *sys.argv[1:]],
                      stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                      creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0)) as collector:
    deadline = threading.Timer(1.5, collector.kill)
    deadline.start()
    try:
        collector.communicate(data)
    finally:
        deadline.cancel()
"""

# The 250ms limit only bounds input handoff to a worker that fails to read.
# The original command already has the input and EOF at that point.
SCRIPT = r'''
$ErrorActionPreference = 'Stop'
try { [Console]::InputEncoding = [Text.UTF8Encoding]::new($false) } catch {}
function Decode([string]$value) {
    [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($value))
}
function StartChild([string]$exe, [string]$arguments, [bool]$quiet) {
    $info = [Diagnostics.ProcessStartInfo]::new($exe, $arguments)
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardInput = $true
    if ($info.PSObject.Properties["StandardInputEncoding"]) {
        $info.StandardInputEncoding = [Text.UTF8Encoding]::new($false)
    }
    $info.RedirectStandardOutput = $quiet
    $info.RedirectStandardError = $quiet
    [Diagnostics.Process]::Start($info)
}
$previous = $null
$result = 0
if (__HAS_ORIGINAL__) {
    try { $previous = StartChild (Decode '__SHELL__') (Decode '__PREVIOUS_ARGS__') $false }
    catch { $result = 1 }
}
try {
    $inputStream = [IO.MemoryStream]::new()
    [Console]::OpenStandardInput().CopyTo($inputStream)
    $data = $inputStream.ToArray()
    $inputStream.Dispose()
    if ($null -ne $previous) {
        $pipe = $previous.StandardInput.BaseStream
        try { $pipe.Write($data, 0, $data.Length) } catch [IO.IOException] {}
        finally { $pipe.Close() }
    }
    if ($data.Length -le __MAX_BYTES__) {
        $worker = $null
        try {
            $worker = StartChild (Decode '__EXE__') (Decode '__CAPTURE_ARGS__') $true
            $pipe = $worker.StandardInput.BaseStream
            $write = $pipe.WriteAsync($data, 0, $data.Length)
            if (!$write.Wait(250)) { throw 'capture input stalled' }
            $pipe.Close()
        } catch {
            if ($null -ne $worker) { try { $worker.Kill() } catch {} }
        } finally {
            if ($null -ne $worker) { $worker.Dispose() }
        }
    }
    if ($null -ne $previous) {
        $previous.WaitForExit()
        $result = $previous.ExitCode
    }
} finally {
    if ($null -ne $previous) { $previous.Dispose() }
}
exit $result
'''.lstrip()


def _b64(value):
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def _script(metadata, *, legacy=False):
    shell, shell_path = metadata["windows_shell"]
    original = metadata["original_command"] or ""
    limit = 7500 if shell == "cmd" else 24000
    if len(original.encode("utf-16le")) // 2 > limit:
        raise ValueError("状态栏命令过长，未修改 Agent 设置。")
    if shell == "bash":
        previous_args = subprocess.list2cmdline(["-c", original])
    elif shell == "powershell":
        previous_args = subprocess.list2cmdline(["-NoProfile", "-NonInteractive", "-Command", original])
    elif shell == "cmd":
        previous_args = f'/d /s /c "{original}"'
    else:
        raise ValueError("不支持的 Windows 状态栏命令环境。")
    quota_args = [metadata["source"], metadata["store"]]
    encoded_meta = _b64(json.dumps(metadata, ensure_ascii=True, separators=(",", ":")))
    if legacy:
        capture_args = subprocess.list2cmdline(["-m", "deskpet_platform.quota_capture", *quota_args])
        body = v2.SCRIPT.replace("__METADATA__", encoded_meta)
        marker = v2.MARKER
    else:
        capture_args = subprocess.list2cmdline(["-c", WATCHDOG, *quota_args])
        body = (SCRIPT.replace("__HAS_ORIGINAL__", "$true" if original else "$false")
                .replace("__SHELL__", _b64(shell_path)).replace("__EXE__", _b64(metadata["executable"]))
                .replace("__MAX_BYTES__", str(MAX_INPUT_BYTES)))
        marker = MARKER
    return (marker + encoded_meta + "\n" + body.replace("__CAPTURE_ARGS__", _b64(capture_args))
            .replace("__PREVIOUS_ARGS__", _b64(previous_args)))


def command(metadata):
    script = _script(metadata)
    compressed = base64.b64encode(gzip.compress(script.encode("utf-8"), mtime=0)).decode("ascii")
    bootstrap = BOOT_PREFIX + compressed + BOOT_SUFFIX
    result = PREFIX + base64.b64encode(bootstrap.encode("utf-16le")).decode("ascii")
    # cmd.exe limits the complete command line to 8191 characters.
    if len(result) > 7900:
        raise ValueError("状态栏命令过长，未修改 Agent 设置。")
    return result


def metadata(command_text):
    if not isinstance(command_text, str) or not command_text.startswith(PREFIX):
        return None
    try:
        bootstrap = base64.b64decode(command_text[len(PREFIX):], validate=True).decode("utf-16le")
        legacy = bootstrap.startswith(v2.BOOT_PREFIX)
        prefix = v2.BOOT_PREFIX if legacy else BOOT_PREFIX
        suffix = v2.BOOT_SUFFIX if legacy else BOOT_SUFFIX
        if not bootstrap.startswith(prefix):
            return None
        if not bootstrap.endswith(suffix):
            raise ValueError
        compressed = base64.b64decode(bootstrap[len(prefix):-len(suffix)], validate=True)
        with gzip.GzipFile(fileobj=io.BytesIO(compressed)) as stream:
            script = stream.read(131073).decode("utf-8")
        if len(script) > 131072:
            raise ValueError
        first = script.split("\n", 1)[0]
        marker = v2.MARKER if legacy else MARKER
        if not first.startswith(marker):
            raise ValueError
        data = json.loads(base64.b64decode(first[len(marker):], validate=True))
        if _script(data, legacy=legacy) != script:
            raise ValueError
        return data
    except (ValueError, TypeError, KeyError, UnicodeError, IndexError, OSError, EOFError):
        raise ValueError("DeskPet 额度状态栏配置已被修改，请先检查原有设置。") from None
