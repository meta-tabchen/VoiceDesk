[CmdletBinding()]
param([switch]$InstallOnly, [switch]$NoBrowser, [switch]$InstallSync, [switch]$Stop, [switch]$Full, [switch]$CPU, [switch]$InstallModels, [switch]$InstallSpeaker)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$data = Join-Path $root 'data'
$python = Join-Path $root '.venv\Scripts\python.exe'
$app = Join-Path $root 'voicedesk\app.py'
$url = 'http://127.0.0.1:18765'
$profileDir = Join-Path $data 'browser'

function Get-VoiceDeskUv {
    $command = Get-Command uv.exe -CommandType Application -ErrorAction SilentlyContinue
    if ($command) { return @($command)[0].Source }
    $binary = Join-Path $data 'uv.exe'
    if (Test-Path -LiteralPath $binary) { return $binary }
    # Extract uv from a pinned Windows x64 wheel without installing it globally.
    $wheel = Join-Path $data 'uv-download.zip'
    $uri = 'https://files.pythonhosted.org/packages/0d/a4/467c99c76fefa8b1259a1d382a5e49f73068f38a2d58db401504a783ed2c/uv-0.12.1-py3-none-win_amd64.whl'
    Write-Host 'Downloading uv for Windows x64...'
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
    (New-Object Net.WebClient).DownloadFile($uri, $wheel)
    if ((Get-FileHash -LiteralPath $wheel).Hash -ne 'bd02f2da212e6a983115dc64a6fc94e9256c2d60e056d6b669de0a6025aaec05') {
        throw 'uv archive checksum mismatch. Please retry or install uv separately.'
    }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($wheel)
    try {
        $entry = $archive.Entries | Where-Object Name -eq 'uv.exe'
        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, "$binary.tmp", $true)
        Move-Item -LiteralPath "$binary.tmp" -Destination $binary
    } finally { $archive.Dispose() }
    Remove-Item -LiteralPath $wheel
    return $binary
}

function Install-VoiceDesk {
    $requirements = Join-Path $root 'requirements.txt'
    $hash = (Get-FileHash -LiteralPath $requirements).Hash
    $stamp = Join-Path $root '.venv\requirements.sha256'
    if (!$InstallOnly -and (Test-Path -LiteralPath $python) -and (Test-Path -LiteralPath $stamp) -and (Get-Content -LiteralPath $stamp) -eq $hash) { return }
    $uv = Get-VoiceDeskUv
    if (!(Test-Path -LiteralPath $python)) {
        & $uv venv --python 3.12 --no-project (Join-Path $root '.venv')
        if ($LASTEXITCODE) { throw 'Could not prepare Python 3.12.' }
    }
    & $uv pip install --link-mode copy --python $python -r $requirements
    if ($LASTEXITCODE) { throw 'Could not install dependencies. Check your connection and retry.' }
    & $python -I -c 'import fastapi, httpx, pydantic, python_multipart, uvicorn, numpy, scipy.signal, soundfile, av, psutil'
    if ($LASTEXITCODE) { throw 'Python import check failed.' }
    Set-Content -LiteralPath $stamp -Value $hash -Encoding Ascii
}

function Get-VoiceDeskServer {
    $listener = Get-NetTCPConnection -LocalPort 18765 -State Listen -ErrorAction SilentlyContinue
    if (!$listener) { return }
    if (@($listener).Count -ne 1) { throw 'Multiple listeners on port 18765. Leaving them untouched.' }
    $owner = Get-CimInstance Win32_Process -Filter "ProcessId=$($listener.OwningProcess)"
    $appArgument = '(?:^|\s)"?' + [regex]::Escape($app) + '"?\s*$'
    if ($listener.LocalAddress -ne '127.0.0.1' -or $owner.Name -ne 'python.exe' -or
        $owner.CommandLine -notmatch $appArgument) {
        throw 'Port 18765 belongs to another application. Leaving it untouched.'
    }
    return $owner.ProcessId
}

function Get-VoiceDeskWindow {
    $rows = Get-CimInstance Win32_Process -Filter "Name='msedge.exe' OR Name='chrome.exe'"
    foreach ($row in $rows) {
        if (([string]$row.CommandLine).IndexOf($profileDir, [StringComparison]::OrdinalIgnoreCase) -lt 0) { continue }
        $proc = Get-Process -Id $row.ProcessId -ErrorAction SilentlyContinue
        if ($proc.MainWindowHandle) { return $proc }
    }
}

function Open-VoiceDeskWindow {
    $existing = Get-VoiceDeskWindow
    if ($existing) {
        Add-Type -Namespace VoiceDesk -Name Desktop -MemberDefinition '
            [System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool ShowWindowAsync(System.IntPtr h, int n);
            [System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool SetForegroundWindow(System.IntPtr h);'
        [void][VoiceDesk.Desktop]::ShowWindowAsync($existing.MainWindowHandle, 9)
        [void][VoiceDesk.Desktop]::SetForegroundWindow($existing.MainWindowHandle)
        return
    }
    foreach ($exe in 'Microsoft\Edge\Application\msedge.exe','Google\Chrome\Application\chrome.exe') {
        foreach ($base in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
            if (!$base) { continue }
            $browser = Join-Path $base $exe
            if (Test-Path -LiteralPath $browser) {
                Start-Process -FilePath $browser -ArgumentList @("--app=$url/", ('--user-data-dir="{0}"' -f $profileDir), '--no-first-run', '--no-default-browser-check', '--disable-sync', '--disable-gpu', '--disable-gpu-compositing')
                for ($i = 0; $i -lt 20; $i++) {
                    Start-Sleep -Milliseconds 500
                    if (Get-VoiceDeskWindow) { break }
                }
                return
            }
        }
    }
    Write-Host "Open $url/ in your browser."
    Read-Host 'Press Enter to close this message' | Out-Null
}

$lock = [Threading.Mutex]::new($false, 'Local\VoiceDesk-OSS-18765')
$locked = $false
$server = $null
Push-Location -LiteralPath $root
try {
    try { $locked = $lock.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
    if (!$locked) { Write-Host 'VoiceDesk is already starting.'; return }
    if ($Stop) {
        $serverId = Get-VoiceDeskServer
        if (!$serverId) { Write-Host 'VoiceDesk is not running.'; return }
        $process = Get-Process -Id $serverId
        if ((Get-VoiceDeskServer) -ne $serverId) { throw 'Server changed. Please retry.' }
        Stop-Process -InputObject $process -ErrorAction Stop
        if (!$process.WaitForExit(10000)) { throw 'VoiceDesk has not stopped yet.' }
        Write-Host 'VoiceDesk stopped.'
        return
    }
    $null = [IO.Directory]::CreateDirectory($data)
    $env:PYTHONUTF8 = '1'
    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONPATH = $null
    $env:HF_HOME = Join-Path $root 'models\hf'
    $env:HF_HUB_OFFLINE = '1'
    $env:UV_HTTP_TIMEOUT = '180'
    if ($CPU) { $env:VOICEDESK_OSS_CPU = '1' }
    if ($Full -or $InstallSync -or $InstallSpeaker -or $InstallModels) {
        if (Get-VoiceDeskServer) { throw 'Finish all tasks and run Start-VoiceDesk.cmd -Stop before updating.' }
        Install-VoiceDesk
        $opts = @()
        if ($Full -or $InstallSync) { $opts += '--sync' }
        if ($Full -or $InstallModels -or $InstallSpeaker) { $opts += '--speaker' }
        if ($Full -or $InstallModels) { $opts += '--models' }
        & $python -B .\voicedesk\install_components.py @opts
        if ($LASTEXITCODE) { throw 'Component installation incomplete. Re-run the installer to resume.' }
        if (!$Full -or $InstallOnly) { return }
    }
    if ($InstallOnly) { Install-VoiceDesk; Write-Host 'VoiceDesk dependencies ready.'; return }
    if (!(Get-VoiceDeskServer)) {
        Install-VoiceDesk
        $server = Start-Process -FilePath $python -ArgumentList ('-u "{0}"' -f $app) -WorkingDirectory $root -WindowStyle Hidden -PassThru -RedirectStandardOutput "$data\server.log" -RedirectStandardError "$data\server-error.log"
    }
    $ready = $false
    for ($i = 0; $i -lt 480; $i++) {
        if ($server -and $server.HasExited) { break }
        try {
            $version = Invoke-RestMethod "$url/api/ui-version" -TimeoutSec 2 -MaximumRedirection 0
            if ($version.short_version) { $ready = $true; break }
        } catch {}
        Start-Sleep -Milliseconds 250
    }
    if (!$ready -or !(Get-VoiceDeskServer)) { throw "Startup failed. Check $data\server-error.log" }
    Write-Host "VoiceDesk $($version.short_version) ready at $url/"
    if (!$NoBrowser) { Open-VoiceDeskWindow }
} finally {
    Pop-Location
    if ($locked) { $lock.ReleaseMutex() }
    $lock.Dispose()
}
