#requires -Version 5.1
<#
.SYNOPSIS
Robot Control Monitor の Pi 仮想画面に接続します。

.DESCRIPTION
引数なしで実行するとメニューを開きます。初回は接続先 (user@hostname) とパスワードを聞き、
この PC 専用の SSH 鍵を Pi に登録します。次回からはパスワードなしで接続します。
#>
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$Target,
    [ValidateRange(0, 65535)]
    [int]$SshPort = 0,
    [switch]$Connect,
    [switch]$Status,
    [switch]$Stop,
    [switch]$Logs,
    [switch]$Configure,
    [switch]$Offline,
    [switch]$NoViewer
)

$ErrorActionPreference = 'Stop'
$OnWindows = ($PSVersionTable.PSEdition -eq 'Desktop') -or $IsWindows
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

$Actions = @($Connect, $Status, $Stop, $Logs) | Where-Object { $_ }
if (@($Actions).Count -gt 1) { throw '-Connect / -Status / -Stop / -Logs はどれか一つを指定してください。' }
$Interactive = -not [Console]::IsInputRedirected -and -not [Console]::IsOutputRedirected
if (-not ($Connect -or $Status -or $Stop -or $Logs) -and -not $Interactive) { $Connect = [switch]$true }

function Find-Exe([string]$Name) {
    $Command = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($Command) { return $Command.Source }
}
$Ssh = Find-Exe ssh
$Scp = Find-Exe scp
$Keygen = Find-Exe ssh-keygen
$Tar = Find-Exe tar
if (-not ($Ssh -and $Scp -and $Keygen -and $Tar)) {
    Write-Host 'OpenSSH クライアント (ssh, scp, ssh-keygen) と tar が必要です。' -ForegroundColor Red
    Write-Host 'Windows の「設定 → システム → オプション機能」から OpenSSH クライアントを追加してください。'
    exit 1
}

$ConfigDir = Join-Path ([Environment]::GetFolderPath('ApplicationData', 'DoNotVerify')) 'robot-control-monitor'
$ConfigFile = Join-Path $ConfigDir 'ssh-target'
$Key = Join-Path $ConfigDir 'id_ed25519'
$TunnelPidFile = Join-Path $ConfigDir 'tunnel.pid'
$TargetPattern = '^[a-zA-Z0-9._:-]+@[a-zA-Z0-9._:-]+$'
$Helpers = @('prepare-pi-remote.sh', 'setup-offline.sh', 'setup-pi.sh', 'launch-pi-remote.sh', 'launch-pi.sh', 'tui.sh')
# Sent whenever the copy on the Pi differs, so app and model updates reach the Pi.
$AppFiles = @('app.py', 'detector.py', 'requirements-pi.txt', 'models/robot_panel/model.json',
    'models/robot_panel/best.pt', 'models/robot_panel/best_ncnn_model/model.ncnn.param',
    'models/robot_panel/best_ncnn_model/model.ncnn.bin', 'models/robot_panel/best_ncnn_model/metadata.yaml')

$script:LoginReady = $false
$script:KeyLogin = $false
$script:PiState = 'unknown'
$script:PiPid = ''
$script:RemoteHome = ''
$script:Tunnel = $null
$script:TunnelPort = 0
$script:Message = ''
$script:MessageColor = 'Gray'
$script:MenuSelection = 1

# ------------------------------------------------------------------ display

function Write-Rule { Write-Host '  ────────────────────────────────────────────────' -ForegroundColor DarkGray }

function Write-Row([string]$Label, [string]$Value, [string]$Color = 'Gray') {
    Write-Host "  $Label  " -NoNewline -ForegroundColor DarkGray
    Write-Host $Value -ForegroundColor $Color
}

function Set-Message([string]$Text, [string]$Kind = 'ok') {
    switch ($Kind) {
        'ok' { $script:Message = "✓ $Text"; $script:MessageColor = 'Green' }
        'warn' { $script:Message = "! $Text"; $script:MessageColor = 'Yellow' }
        default { $script:Message = "✗ $Text"; $script:MessageColor = 'Red' }
    }
}

function Get-StateLabel {
    switch ($script:PiState) {
        'running' { return @("● 稼働中  PID $($script:PiPid)", 'Green') }
        'starting' { return @('● 起動中', 'Yellow') }
        'stopped' { return @('○ 停止中', 'DarkGray') }
        'unsetup' { return @('○ 未セットアップ', 'Yellow') }
        'offline' { return @('✗ 接続できません', 'Red') }
        'unsupported' { return @('✗ Raspberry Pi OS 64-bit ではありません', 'Red') }
        default { return @('? 不明', 'DarkGray') }
    }
}

function Wait-Return {
    Write-Host ''
    Write-Host '  Enterでメニューに戻ります' -NoNewline -ForegroundColor DarkGray
    if ($Interactive) { [void][Console]::ReadKey($true) }
    Write-Host ''
}

# Items are @(action, label) pairs. Returns the chosen action or 'quit'.
function Show-Menu([scriptblock]$Header, [object[]]$Items) {
    $Selected = [Math]::Max(1, [Math]::Min($script:MenuSelection, $Items.Count))
    while ($true) {
        Clear-Host
        & $Header
        Write-Rule
        for ($Index = 1; $Index -le $Items.Count; $Index++) {
            $Label = $Items[$Index - 1][1]
            if ($Index -eq $Selected) {
                Write-Host '  ' -NoNewline
                Write-Host (" ▸ {0}  {1} " -f $Index, $Label) -ForegroundColor Black -BackgroundColor Gray
            } else {
                Write-Host '     ' -NoNewline
                Write-Host $Index -NoNewline -ForegroundColor Cyan
                Write-Host "  $Label"
            }
        }
        Write-Host '     ' -NoNewline
        Write-Host 'q' -NoNewline -ForegroundColor Cyan
        Write-Host '  終了'
        Write-Rule
        Write-Host '  ↑↓ 選択   Enter 決定   数字 直接実行   q 終了' -ForegroundColor DarkGray
        if ($script:Message) {
            Write-Host ''
            Write-Host "  $($script:Message)" -ForegroundColor $script:MessageColor
        }
        $Pressed = [Console]::ReadKey($true)
        $Chosen = 0
        switch ($Pressed.Key) {
            'UpArrow' { $Selected = if ($Selected -gt 1) { $Selected - 1 } else { $Items.Count } }
            'DownArrow' { $Selected = if ($Selected -lt $Items.Count) { $Selected + 1 } else { 1 } }
            'Enter' { $Chosen = $Selected }
            'Escape' { Clear-Host; return 'quit' }
            'Q' { Clear-Host; return 'quit' }
            default {
                $Number = 0
                if ([int]::TryParse([string]$Pressed.KeyChar, [ref]$Number) -and $Number -ge 1 -and $Number -le $Items.Count) {
                    $Chosen = $Number
                }
            }
        }
        if ($Chosen) {
            $script:MenuSelection = $Chosen
            $script:Message = ''
            Clear-Host
            return $Items[$Chosen - 1][0]
        }
    }
}

# ------------------------------------------------------------------ settings

function Save-Config {
    New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
    Set-Content -LiteralPath $ConfigFile -Value "$script:Target $script:SshPort" -Encoding Ascii
}

function Read-Target {
    $DefaultTarget = if ($script:Target) { $script:Target } else { 'admin@extimsah.local' }
    $DefaultPort = if ($script:SshPort) { $script:SshPort } else { 22 }
    Clear-Host
    Write-Host ''
    Write-Host '  接続先の設定' -ForegroundColor White
    Write-Rule
    Write-Host '  Piの user@hostname を入力してください。IPアドレスも使えます。'
    Write-Host ''
    while ($true) {
        $Answer = Read-Host "  接続先 [$DefaultTarget]"
        if (-not $Answer) { $Answer = $DefaultTarget }
        if ($Answer -notmatch '@') { $Answer = "admin@$Answer" }
        if ($Answer -match $TargetPattern) { break }
        Write-Host '  ✗ user@hostname の形式で入力してください。' -ForegroundColor Red
    }
    while ($true) {
        $PortText = Read-Host "  SSHポート [$DefaultPort]"
        if (-not $PortText) { $PortText = "$DefaultPort" }
        $Port = 0
        if ([int]::TryParse($PortText, [ref]$Port) -and $Port -ge 1 -and $Port -le 65535) { break }
        Write-Host '  ✗ 1〜65535 の番号を入力してください。' -ForegroundColor Red
    }
    $script:Target = $Answer
    $script:SshPort = $Port
    Save-Config
    $script:LoginReady = $false
    $script:KeyLogin = $false
}

$SavedTarget = ''
$SavedPort = 0
if (Test-Path -LiteralPath $ConfigFile) {
    $Parts = "$(Get-Content -LiteralPath $ConfigFile -TotalCount 1)".Trim() -split '\s+'
    $SavedTarget = $Parts[0]
    if ($Parts.Count -gt 1) { [void][int]::TryParse($Parts[1], [ref]$SavedPort) }
}
if ($Target) {
    if ($Target -notmatch '@') { $Target = "admin@$Target" }
    if ($Target -notmatch $TargetPattern) { throw 'SSH接続先の形式が正しくありません。' }
    if ($Target -eq $SavedTarget -and -not $SshPort) { $SshPort = $SavedPort }
} elseif ($SavedTarget) {
    $Target = $SavedTarget
    if (-not $SshPort) { $SshPort = $SavedPort }
}
$script:Target = $Target
$script:SshPort = $SshPort
if (-not $script:Target -or $Configure) {
    if (-not $Interactive) {
        Write-Host '接続先が未設定です。対話型の PowerShell で実行するか、user@hostname を指定してください。' -ForegroundColor Red
        exit 2
    }
    Read-Target
}
if (-not $script:SshPort) { $script:SshPort = 22 }

# ------------------------------------------------------------------ SSH

if (-not (Test-Path -LiteralPath $Key)) {
    New-Item -ItemType Directory -Force -Path $ConfigDir | Out-Null
    $Comment = "robot-control-monitor@$([Environment]::MachineName)"
    # Start-Process passes the string as-is, so the empty passphrase survives on every PowerShell version.
    $Generator = Start-Process -FilePath $Keygen -ArgumentList "-q -t ed25519 -N `"`" -C $Comment -f `"$Key`"" -NoNewWindow -Wait -PassThru
    if ($Generator.ExitCode -ne 0) { throw 'SSH鍵を作成できませんでした。' }
}

function Get-SshBase {
    $Options = @('-p', "$script:SshPort", '-i', $Key, '-o', 'ConnectTimeout=8',
        '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=3')
    if ($script:KeyLogin) { $Options += @('-o', 'BatchMode=yes') }
    return $Options
}

function ConvertTo-RemoteCommand([string]$ScriptText) {
    # Windows PowerShell 5.1 mangles embedded quotes, so the POSIX script travels as base64.
    $Bytes = [Text.Encoding]::UTF8.GetBytes(($ScriptText -replace "`r`n", "`n") + "`n")
    $Encoded = [Convert]::ToBase64String($Bytes)
    return "f=`$(mktemp) && printf %s $Encoded | base64 -d > `$f && sh `$f; r=`$?; rm -f `$f; exit `$r"
}

function Join-Arguments([string[]]$Values) {
    return (($Values | ForEach-Object { if ($_ -match '[\s"]' -or $_ -eq '') { '"' + $_.Replace('"', '\"') + '"' } else { $_ } }) -join ' ')
}

# Runs a POSIX script on the Pi.
# -Quiet returns stdout and keeps the SSH error in $script:LastError; otherwise ssh owns the console,
# which keeps prompts such as sudo visible even while PowerShell captures function output.
function Invoke-Pi {
    param([string]$ScriptText, [switch]$Tty, [switch]$Batch, [switch]$AcceptNew, [switch]$Quiet)
    $ErrorActionPreference = 'Continue'
    $Options = Get-SshBase
    if ($Batch -and -not $script:KeyLogin) { $Options += @('-o', 'BatchMode=yes') }
    if ($AcceptNew) { $Options += @('-o', 'StrictHostKeyChecking=accept-new') }
    $Options += $(if ($Tty) { '-t' } else { '-T' })
    $Remote = ConvertTo-RemoteCommand $ScriptText
    if (-not $Quiet) {
        $Process = Start-Process -FilePath $Ssh -ArgumentList (Join-Arguments ($Options + @('--', $script:Target, $Remote))) -NoNewWindow -Wait -PassThru
        $global:LASTEXITCODE = $Process.ExitCode
        return
    }
    $ErrorFile = [IO.Path]::GetTempFileName()
    try {
        $Output = & $Ssh -E $ErrorFile @Options -- $script:Target $Remote 2> $null
        $Code = $LASTEXITCODE
        $script:LastError = "$(Get-Content -LiteralPath $ErrorFile | Where-Object { "$_".Trim() } | Select-Object -Last 1)".Trim()
    } finally {
        Remove-Item -LiteralPath $ErrorFile -ErrorAction SilentlyContinue
    }
    $global:LASTEXITCODE = $Code
    return $Output
}

function Connect-Pi {
    $script:LoginReady = $false
    [void](Invoke-Pi 'true' -Batch -Quiet)
    if ($LASTEXITCODE -eq 0) {
        $script:KeyLogin = $true
    } else {
        if ("$script:LastError" -match 'resolve|timed out|refused|unreachable|no route' -or -not $Interactive) {
            $script:PiState = 'offline'
            Set-Message "接続できません: $script:LastError" 'error'
            return $false
        }
        Write-Host ''
        Write-Host "  $script:Target にパスワードで一度ログインし、"
        Write-Host '  このPC専用のSSH鍵を登録します。次回からはパスワードなしで接続します。'
        Write-Host ''
        $PublicKey = "$(Get-Content -LiteralPath "$Key.pub" -TotalCount 1)".Trim()
        $Install = @'
umask 077
mkdir -p "$HOME/.ssh"
key='__KEY__'
touch "$HOME/.ssh/authorized_keys"
grep -qxF -- "$key" "$HOME/.ssh/authorized_keys" || printf '%s\n' "$key" >> "$HOME/.ssh/authorized_keys"
'@
        Invoke-Pi $Install.Replace('__KEY__', $PublicKey) -AcceptNew
        if ($LASTEXITCODE -ne 0) {
            $script:PiState = 'offline'
            Set-Message 'ログインできませんでした。パスワードか接続先を確認してください。' 'error'
            return $false
        }
        [void](Invoke-Pi 'true' -Batch -Quiet)
        $script:KeyLogin = ($LASTEXITCODE -eq 0)
        if ($script:KeyLogin) {
            Set-Message '鍵を登録しました。次回からパスワードなしで接続します。'
        } else {
            Set-Message 'Piが鍵ログインを受け付けないため、毎回パスワードを使います。' 'warn'
        }
    }
    $script:LoginReady = $true
    return (Update-Pi)
}

$StateScript = 'cd "$HOME/Robot_Control_Monitor" 2>/dev/null && ./launch-pi-remote.sh --state'

function Set-State([string[]]$Lines) {
    $Line = @($Lines | Where-Object { $_ -match '^(running|starting) \d+$|^stopped$' } | Select-Object -Last 1)
    $script:PiPid = ''
    if ($Line.Count -eq 0) { $script:PiState = 'unknown'; return }
    $Word, $Number = "$($Line[0])" -split ' ', 2
    $script:PiState = $Word
    $script:PiPid = "$Number"
}

function Update-State {
    $Output = Invoke-Pi $StateScript -Quiet
    if ($LASTEXITCODE -eq 255) { $script:PiState = 'offline'; return $false }
    Set-State $Output
    return $true
}

# Checks the Pi, records its home directory, and sends helpers plus changed app files.
function Update-Pi {
    $Present = @($AppFiles | Where-Object { Test-Path -LiteralPath (Join-Path $PSScriptRoot $_) })
    $Probe = @'
if [ ! -r /etc/rpi-issue ] || [ "$(dpkg --print-architecture 2>/dev/null)" != arm64 ]; then
    echo ROBOT_UNSUPPORTED=1
    exit 0
fi
mkdir -p "$HOME/Robot_Control_Monitor"
printf 'ROBOT_HOME=%s\n' "$HOME"
cd "$HOME/Robot_Control_Monitor"
sha256sum -- __FILES__ 2>/dev/null | sed 's/^/ROBOT_SUM /'
exit 0
'@
    $Info = @(Invoke-Pi $Probe.Replace('__FILES__', ($Present -join ' ')) -Quiet)
    if ($LASTEXITCODE -ne 0) { $script:PiState = 'offline'; return $false }
    if ($Info -contains 'ROBOT_UNSUPPORTED=1') { $script:PiState = 'unsupported'; return $false }
    $HomeLine = "$($Info | Where-Object { "$_" -like 'ROBOT_HOME=/*' } | Select-Object -First 1)"
    if (-not $HomeLine) { $script:PiState = 'offline'; Set-Message 'Piのホームディレクトリを取得できませんでした。' 'error'; return $false }
    $script:RemoteHome = $HomeLine.Substring(11)
    $RemoteSums = @($Info | Where-Object { "$_" -like 'ROBOT_SUM *' } | ForEach-Object { "$_".Substring(10) })
    $Changed = @($Present | Where-Object {
            $Sum = (Get-FileHash -Algorithm SHA256 -LiteralPath (Join-Path $PSScriptRoot $_)).Hash.ToLowerInvariant()
            $RemoteSums -notcontains "$Sum  $_"
        })
    if ($Changed.Count) { Write-Host "  Piにアプリを転送しています（$($Changed.Count) ファイル）…" }
    if (-not (Send-Files $Changed)) { return $false }
    if ($Changed.Count -and $script:PiState -in 'running', 'starting') {
        Set-Message 'アプリを更新しました。Pi側を再起動すると反映されます。' 'warn'
    } elseif ($Changed.Count -and -not $script:Message) {
        Set-Message 'Piのアプリを最新にしました。'
    }
    return $true
}

function Send-Files([string[]]$Changed = @()) {
    $ErrorActionPreference = 'Continue'
    $Files = @($Helpers) + @($Changed)
    $ArchiveName = ".robot-monitor-$([Guid]::NewGuid().ToString('N')).tar"
    $LocalArchive = Join-Path ([IO.Path]::GetTempPath()) $ArchiveName
    $User, $PiHost = $script:Target -split '@', 2
    $ScpTarget = if ($PiHost.Contains(':')) { "$User@[$PiHost]" } else { $script:Target }
    $ScpOptions = @('-q', '-P', "$script:SshPort", '-i', $Key, '-o', 'ConnectTimeout=8')
    if ($script:KeyLogin) { $ScpOptions += @('-o', 'BatchMode=yes') }
    try {
        & $Tar -cf $LocalArchive -C $PSScriptRoot @Files
        if ($LASTEXITCODE -ne 0) { Set-Message 'モニターのファイルをまとめられませんでした。' 'error'; return $false }
        & $Scp @ScpOptions -- $LocalArchive "${ScpTarget}:$ArchiveName"
        if ($LASTEXITCODE -ne 0) { Set-Message 'Piにファイルを転送できませんでした。' 'error'; return $false }
    } finally {
        Remove-Item -LiteralPath $LocalArchive -ErrorAction SilentlyContinue
    }
    $Extract = @'
set -eu
archive="$HOME/__ARCHIVE__"
trap 'rm -f -- "$archive"' EXIT
cd "$HOME/Robot_Control_Monitor"
tar -xf "$archive"
chmod +x __HELPERS__
'@
    $Extract = $Extract.Replace('__ARCHIVE__', $ArchiveName).Replace('__HELPERS__', ($Helpers -join ' '))
    $Output = Invoke-Pi "$Extract`n$StateScript" -Quiet
    if ($LASTEXITCODE -ne 0) { Set-Message "Piでファイルを展開できませんでした: $script:LastError" 'error'; return $false }
    Set-State $Output
    return $true
}

function Test-PortFree([int]$Port) {
    try {
        $Listener = [Net.Sockets.TcpListener]::new([Net.IPAddress]::Loopback, $Port)
        $Listener.Start()
        $Listener.Stop()
        return $true
    } catch { return $false }
}

function Test-PortOpen([int]$Port) {
    $Client = [Net.Sockets.TcpClient]::new()
    try { return $Client.ConnectAsync('127.0.0.1', $Port).Wait(300) -and $Client.Connected } catch { return $false } finally { $Client.Dispose() }
}

function Stop-Tunnel {
    if ($script:Tunnel -and -not $script:Tunnel.HasExited) {
        try { $script:Tunnel.Kill() } catch { }
    }
    $script:Tunnel = $null
    $script:TunnelPort = 0
    Remove-Item -LiteralPath $TunnelPidFile -ErrorAction SilentlyContinue
}

# A closed window leaves the hidden ssh.exe behind; stop it on the next run.
function Stop-StaleTunnel {
    if (-not (Test-Path -LiteralPath $TunnelPidFile)) { return }
    $OldId = 0
    [void][int]::TryParse("$(Get-Content -LiteralPath $TunnelPidFile -TotalCount 1)", [ref]$OldId)
    if ($OldId -and $OnWindows) {
        $Old = Get-CimInstance Win32_Process -Filter "ProcessId=$OldId" -ErrorAction SilentlyContinue
        if ($Old -and "$($Old.CommandLine)" -like '*robot-control-monitor/remote/vnc.sock*') {
            Stop-Process -Id $OldId -Force -ErrorAction SilentlyContinue
        }
    }
    Remove-Item -LiteralPath $TunnelPidFile -ErrorAction SilentlyContinue
}

function Start-Tunnel {
    if ($script:Tunnel -and -not $script:Tunnel.HasExited) { return $true }
    $Socket = "$script:RemoteHome/.cache/robot-control-monitor/remote/vnc.sock"
    foreach ($Port in 5901..5910) {
        if (-not (Test-PortFree $Port)) { continue }
        $TunnelOptions = @('-o', 'ExitOnForwardFailure=yes', '-N')
        if ($script:KeyLogin) { $TunnelOptions += '-n' }
        $Arguments = Join-Arguments ((Get-SshBase) + $TunnelOptions + @(
                '-L', "127.0.0.1:${Port}:$Socket", '--', $script:Target))
        if (-not $OnWindows) {
            $Process = Start-Process -FilePath $Ssh -ArgumentList $Arguments -PassThru -NoNewWindow
        } elseif ($script:KeyLogin) {
            $Process = Start-Process -FilePath $Ssh -ArgumentList $Arguments -PassThru -WindowStyle Hidden
        } else {
            Write-Host '  新しいウィンドウでPiのパスワードを入力してください。そのウィンドウは開いたままにします。'
            $Process = Start-Process -FilePath $Ssh -ArgumentList $Arguments -PassThru
        }
        for ($Attempt = 0; $Attempt -lt 60; $Attempt++) {
            if ($Process.HasExited) { break }
            if (Test-PortOpen $Port) {
                $script:Tunnel = $Process
                $script:TunnelPort = $Port
                Set-Content -LiteralPath $TunnelPidFile -Value $Process.Id -Encoding Ascii
                return $true
            }
            Start-Sleep -Milliseconds 250
        }
        if (-not $Process.HasExited) { try { $Process.Kill() } catch { } }
    }
    return $false
}

function Open-Viewer {
    $Address = "127.0.0.1::$script:TunnelPort"
    $Viewer = $null
    if ($OnWindows -and -not $NoViewer) {
        $Candidates = @(
            (Find-Exe vncviewer), (Find-Exe tvnviewer),
            "$env:ProgramFiles\TigerVNC\vncviewer.exe",
            "$env:ProgramFiles\RealVNC\VNC Viewer\vncviewer.exe",
            "$env:ProgramFiles\TightVNC\tvnviewer.exe",
            "${env:ProgramFiles(x86)}\TigerVNC\vncviewer.exe",
            "${env:ProgramFiles(x86)}\RealVNC\VNC Viewer\vncviewer.exe"
        )
        $Viewer = $Candidates | Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Select-Object -First 1
    }
    if ($Viewer) {
        # Ask for Tight + JPEG; lossless encodings send ~0.75 MB per camera frame.
        $Name = [IO.Path]::GetFileNameWithoutExtension($Viewer).ToLowerInvariant()
        $ViewerArguments = if ($Name -eq 'tvnviewer') {
            "-host=127.0.0.1 -port=$script:TunnelPort -encoding=tight -jpegimagequality=7 -compressionlevel=2"
        } elseif ($Viewer -like '*TigerVNC*' -or $Name -eq 'vncviewer' -and $Viewer -notlike '*RealVNC*') {
            "-AutoSelect=0 -PreferredEncoding=Tight -FullColor=1 -QualityLevel=7 $Address"
        } else {
            $Address
        }
        Start-Process -FilePath $Viewer -ArgumentList $ViewerArguments | Out-Null
        Set-Message "ビューアを開きました ($Address)。"
        return
    }
    $Copied = $false
    if ($OnWindows) { try { Set-Clipboard -Value $Address; $Copied = $true } catch { } }
    if ($Copied) {
        Set-Message "VNCビューアで $Address を開いてください（クリップボードにコピーしました）。"
    } else {
        Set-Message "VNCビューアで $Address を開いてください。"
    }
}

# Prepares and starts the Pi screen when needed, then forwards and opens it.
function Start-Screen {
    if ($script:PiState -ne 'running') {
        Write-Host 'Piの準備を確認しています…'
        $Mode = if ($Offline) { '1' } else { '0' }
        Invoke-Pi "cd ~/Robot_Control_Monitor && ROBOT_MONITOR_OFFLINE=$Mode ./prepare-pi-remote.sh && ./launch-pi-remote.sh --start" -Tty
        if ($LASTEXITCODE -ne 0) {
            Write-Host ''
            Write-Host '✗ 起動できませんでした。上のメッセージを確認してください。' -ForegroundColor Red
            if ($Interactive) { Wait-Return }
            [void](Update-State)
            Set-Message '起動できませんでした。' 'error'
            return $false
        }
    }
    if (-not (Start-Tunnel)) {
        Set-Message 'SSH転送を開始できません。ポート5901〜5910を確認してください。' 'error'
        return $false
    }
    [void](Update-State)
    Open-Viewer
    return $true
}

# ------------------------------------------------------------------ one-shot commands

function Exit-WithMessage {
    if ($script:PiState -eq 'unsupported') {
        Write-Host '接続先には Raspberry Pi OS 64-bit が必要です。' -ForegroundColor Red
    } elseif ($script:Message) {
        Write-Host $script:Message -ForegroundColor $script:MessageColor
    }
    exit 1
}

Stop-StaleTunnel
try {
    if ($Status -or $Stop -or $Logs) {
        if (-not (Connect-Pi)) { Exit-WithMessage }
        $Action = if ($Stop) { '--stop' } elseif ($Logs) { '--logs' } else { '--status' }
        Invoke-Pi "cd ~/Robot_Control_Monitor && exec ./launch-pi-remote.sh $Action"
        exit $LASTEXITCODE
    }
    if ($Connect) {
        if (-not (Connect-Pi)) { Exit-WithMessage }
        if (-not (Start-Screen)) { Exit-WithMessage }
        Write-Host $script:Message -ForegroundColor $script:MessageColor
        Write-Host "VNC接続先は 127.0.0.1::$script:TunnelPort です。Ctrl+C で転送を終了します（Piの画面は動き続けます）。"
        while (-not $script:Tunnel.WaitForExit(500)) { }
        exit 0
    }

    # -------------------------------------------------------------- menu

    $Header = {
        Write-Host ''
        Write-Host '  Robot Control Monitor' -NoNewline -ForegroundColor White
        Write-Host '  リモート操作' -ForegroundColor DarkGray
        Write-Rule
        $Destination = if ($script:SshPort -eq 22) { $script:Target } else { "$script:Target (ポート $script:SshPort)" }
        Write-Row '接続先  ' $Destination
        if (-not $script:LoginReady) { Write-Row 'ログイン' '未接続' 'DarkGray' }
        elseif ($script:KeyLogin) { Write-Row 'ログイン' '✓ 自動（SSH鍵）' 'Green' }
        else { Write-Row 'ログイン' '! パスワード' 'Yellow' }
        $Label = Get-StateLabel
        Write-Row 'Piの画面' $Label[0] $Label[1]
        if ($script:Tunnel -and -not $script:Tunnel.HasExited) {
            Write-Row '画面転送' "127.0.0.1::$script:TunnelPort  (このメニューを開いている間)" 'Green'
        }
        if ($Offline) { Write-Row '準備    ' 'オフライン (Piでダウンロードしない)' }
    }

    Clear-Host
    Write-Host ''
    Write-Host "  $script:Target に接続しています…"
    [void](Connect-Pi)
    while ($true) {
        if ($script:Tunnel -and $script:Tunnel.HasExited) { Stop-Tunnel }
        $Items = @()
        $Running = $script:PiState -eq 'running'
        if ($script:PiState -eq 'offline' -or -not $script:LoginReady) {
            $Items += , @('connect', '再接続')
        } elseif ($script:PiState -eq 'unsupported') {
        } elseif ($Running -and $script:Tunnel) {
            $Items += , @('view', '画面を開く（VNCビューア）')
        } elseif ($Running) {
            $Items += , @('view', '画面に接続')
        } else {
            $Items += , @('view', '起動して画面を開く')
        }
        if ($script:LoginReady -and $script:PiState -ne 'unsupported') {
            if ($Running -or $script:PiState -eq 'starting') {
                $Items += , @('restart', 'Pi側を再起動')
                $Items += , @('stop', 'Pi側を停止')
            }
            $Items += , @('refresh', '状態を更新')
            $Items += , @('logs', 'Piのログを見る')
        }
        if ($Offline) { $Items += , @('offline', 'Piでのダウンロード: 禁止 → 許可にする') }
        else { $Items += , @('offline', 'Piでのダウンロード: 許可 → 禁止にする') }
        $Items += , @('target', '接続先を変更')

        $Choice = Show-Menu $Header $Items
        switch ($Choice) {
            'quit' { break }
            'connect' {
                Write-Host ''
                Write-Host "  $script:Target に接続しています…"
                [void](Connect-Pi)
            }
            'view' {
                if ($Running -and $script:Tunnel) { Open-Viewer } else { [void](Start-Screen) }
            }
            'refresh' { if (Update-State) { Set-Message '状態を更新しました。' } }
            { $_ -in 'restart', 'stop' } {
                Write-Host ''
                Invoke-Pi "cd ~/Robot_Control_Monitor && ./launch-pi-remote.sh --$Choice"
                if ($LASTEXITCODE -eq 0) {
                    if ($Choice -eq 'stop') { Set-Message 'Pi側の画面を停止しました。' } else { Set-Message 'Pi側の画面を再起動しました。' }
                } else {
                    Wait-Return
                }
                [void](Update-State)
            }
            'logs' {
                Write-Host '  Piのログ（最新40行）' -ForegroundColor White
                Write-Host ''
                Invoke-Pi 'tail -n 40 "$HOME/.cache/robot-control-monitor/remote/session.log" 2>/dev/null || echo "ログはまだありません。"'
                Wait-Return
            }
            'offline' { $Offline = [switch](-not $Offline) }
            'target' {
                Stop-Tunnel
                Read-Target
                Clear-Host
                Write-Host ''
                Write-Host "  $script:Target に接続しています…"
                [void](Connect-Pi)
            }
        }
        if ($Choice -eq 'quit') { break }
    }
    if ($script:PiState -in 'running', 'starting') {
        Write-Host 'Piのモニターはバックグラウンドで動き続けます。次回も .\connect-pi-remote.ps1 で再接続できます。'
    }
} finally {
    Stop-Tunnel
}
