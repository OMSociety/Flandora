"""生成桥接退出后独立执行的 Windows PowerShell 5.1 更新事务。"""

import json
import re


def render_swap(
    *,
    target: str,
    staging: str,
    archive: str,
    sha256: str,
    backup: str,
    updates: str,
    version: str,
    pid: int,
    token: str,
    port: int,
    grace: int,
) -> str:
    """参数作为 JSON 数据写入脚本；调用方用 UTF-8 BOM 和原始 CRLF 落盘。"""
    if (
        not re.fullmatch(r"[a-zA-Z0-9_-]+", token)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256)
        or pid <= 0
        or not 1 <= port <= 65535
        or grace <= 0
    ):
        raise ValueError("更新任务参数无效")
    params = json.dumps(
        dict(
            target=target,
            staging=staging,
            archive=archive,
            sha256=sha256,
            backup=backup,
            updates=updates,
            version=version,
            pid=pid,
            token=token,
            port=port,
            grace=grace,
        )
    ).replace("'", "''")
    return (f"$job = ConvertFrom-Json '{params}'\n" + _SCRIPT).replace("\n", "\r\n")


_SCRIPT = r"""$ErrorActionPreference = 'Stop'
$utf8 = [Text.UTF8Encoding]::new($false)
$target = $job.target
$backup = $job.backup
$updates = $job.updates
$manager = [IO.Path]::Combine($target, 'Flandora.exe')
$bridge = [IO.Path]::Combine($target, 'Flandora-Bridge.exe')
$log = [IO.Path]::Combine($updates, "apply-$($job.token).log")

function Write-Result($phase, $message) {
    $json = @{phase=$phase; message=$message; version=$job.version; token=$job.token; pid=$PID} |
        ConvertTo-Json -Compress
    $path = [IO.Path]::Combine($updates, 'result.json')
    $tmp = "$path.$($job.token).tmp"
    [IO.File]::WriteAllText($tmp, $json, $utf8)
    # 面板轮询读取期间 Windows 不允许替换；短重试只针对结果登记，不用于程序文件。
    for ($i = 0; $i -lt 50; $i++) {
        try { Publish-File $tmp $path; break }
        catch {
            if ($i -eq 49) { throw }
            Start-Sleep -Milliseconds 100
        }
    }
    Write-Host $message
}

function Publish-File($tmp, $path) {
    if ([IO.File]::Exists($path)) {
        [IO.File]::Replace($tmp, $path, [NullString]::Value)
    } else { [IO.File]::Move($tmp, $path) }
}

function Get-OurProcesses {
    Get-Process -Name 'Flandora', 'Flandora-Bridge' -ErrorAction SilentlyContinue |
        Where-Object { $_.Path -eq $manager -or $_.Path -eq $bridge }
}

function Stop-OurProcesses {
    $ours = @(Get-OurProcesses)
    if (!$ours.Count) { return }
    $ours | Stop-Process -Force -ErrorAction SilentlyContinue
    for ($i = 0; $i -lt 60; $i++) {
        if (!(Get-OurProcesses)) { return }
        Start-Sleep -Milliseconds 500
    }
    throw '程序仍在运行，不能替换文件'
}

function Start-Manager {
    # 由交互式资源管理器启动，以免管理员权限传给新进程。
    $env:PYINSTALLER_RESET_ENVIRONMENT = '1'
    Start-Process -FilePath explorer.exe -ArgumentList ('"' + $manager + '"')
}

function Wait-NewPanel {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $previous = $null
    do {
        Start-Sleep -Milliseconds 500
        $ours = @(Get-OurProcesses)
        $owner = $null
        if ($manager -in $ours.Path -and $bridge -in $ours.Path) {
            $listeners = @(Get-NetTCPConnection -LocalPort $job.port -State Listen -ErrorAction SilentlyContinue)
            $owner = $ours | Where-Object { $_.Path -eq $bridge -and $_.Id -in $listeners.OwningProcess } |
                Select-Object -First 1
        }
        if ($owner -and $owner.Id -eq $previous) { return }
        $previous = $owner.Id
    } while ($watch.Elapsed.TotalSeconds -lt $job.grace)
    throw "新桥接未在指定面板端口 $($job.port) 就绪"
}

# 清单只可声明发行文件，不可穿越目录或经链接访问用户目录。
function Package-Path($root, $name) {
    $path = $root
    foreach ($part in $name.Split('/')) {
        if (!$part -or $part -match '[. ]$|[\\:*?"<>|]') { throw "无效的清单路径：$name" }
        $path = [IO.Path]::Combine($path, $part)
        if ((Test-Path -LiteralPath $path) -and
            ([IO.File]::GetAttributes($path) -band [IO.FileAttributes]::ReparsePoint)) {
            throw "程序文件不能经过链接：$name"
        }
    }
    return $path
}

function File-Hash($path) {
    # 从 pwsh 启动的进程可能把 PowerShell 7 的模块目录传给 Windows PowerShell 5.1。
    $sha = [Security.Cryptography.SHA256]::Create()
    $stream = [IO.File]::OpenRead($path)
    try { return [BitConverter]::ToString($sha.ComputeHash($stream)).Replace('-', '') }
    finally { $stream.Dispose(); $sha.Dispose() }
}

function Read-Manifest($root, $expectedVersion) {
    $path = Package-Path $root 'build-info.json'
    $meta = ConvertFrom-Json ([IO.File]::ReadAllText($path))
    if ($expectedVersion -and $meta.version -ne $expectedVersion) { throw '暂存包版本与待安装版本不符' }
    $files = @{'build-info.json'=(File-Hash $path)}
    foreach ($item in $meta.files.PSObject.Properties) {
        $name = $item.Name
        if ($name -notmatch '^(Flandora(-Bridge)?\.exe|README\.md|LICENSE|docs/.+|tools/.+)$' -or
            $item.Value -notmatch '^[0-9a-f]{64}$') { throw "无效的发行文件：$name" }
        $files[$name] = $item.Value
    }
    if (!$files['Flandora.exe'] -or !$files['Flandora-Bridge.exe']) { throw '缺少管理器或桥接程序' }
    return $files
}

function Verify-Files($root, $files) {
    foreach ($name in $files.Keys) {
        if ((File-Hash (Package-Path $root $name)) -ne $files[$name]) { throw "校验失败：$name" }
    }
}

function Copy-Verified($source, $destination, $hash) {
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($destination))
    $tmp = "$destination.$($job.token).tmp"
    [IO.File]::Copy($source, $tmp)
    try {
        if ((File-Hash $tmp) -ne $hash) { throw "复制校验失败：$destination" }
        Publish-File $tmp $destination
    } finally { [IO.File]::Delete($tmp) }
}

function Restore-Original {
    # 单个占用不应妨碍其余文件恢复；存在任何未恢复项都不能启动混合版本。
    $errors = @()
    foreach ($name in $changed) {
        try {
            $dest = Package-Path $target $name
            if ($old.ContainsKey($name)) {
                Copy-Verified (Package-Path $backup $name) $dest $old[$name]
            } else { [IO.File]::Delete($dest) }
        } catch { $errors += $_.Exception.Message }
    }
    if ($errors.Count) { throw ($errors -join '；') }
    Verify-Files $target $old
}

$changed = [Collections.Generic.List[string]]::new()
$restart = $false
$exitCode = 1
try {
    Start-Transcript -LiteralPath $log -Force | Out-Null
    Write-Result 'restarting' '等待旧桥接退出'
    if ((File-Hash $job.archive) -ne $job.sha256.ToUpperInvariant()) {
        throw '安装包与登记的 SHA-256 不一致，未退出桥接'
    }
    $ready = [IO.Path]::Combine($updates, "ready-$($job.token)")
    [IO.File]::WriteAllText("$ready.tmp", [string]$PID, $utf8)
    [IO.File]::Move("$ready.tmp", $ready)
    Wait-Process -Id $job.pid -Timeout 60 -ErrorAction SilentlyContinue
    if (Get-Process -Id $job.pid -ErrorAction SilentlyContinue) { throw '等待旧桥接退出超时，未替换程序' }
    Stop-OurProcesses
    $restart = $true
    $fresh = [IO.Path]::Combine($updates, "apply-stage-$($job.token)")
    if (Test-Path -LiteralPath $fresh) { throw '本次更新的解压目录已存在' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $package = [IO.Compression.ZipFile]::OpenRead($job.archive)
    try { [IO.Compression.ZipFileExtensions]::ExtractToDirectory($package, $fresh) }
    finally { $package.Dispose() }
    $manifests = @(Get-ChildItem -LiteralPath $fresh -Recurse -File -Filter 'build-info.json')
    if ($manifests.Count -ne 1) { throw '安装包中发行清单数量不正确' }
    $newRoot = $manifests[0].DirectoryName
    $new = Read-Manifest $newRoot $job.version
    $old = Read-Manifest $target $null
    Verify-Files $newRoot $new
    foreach ($name in $new.Keys) {
        if (!$old.ContainsKey($name) -and (Test-Path -LiteralPath (Package-Path $target $name))) {
            throw "新文件与本地文件冲突：$name"
        }
    }
    # 备份完整并核验前不改动原文件；只允许替换清单中有归属的路径。
    if (Test-Path -LiteralPath $backup) { throw '备份目录已存在' }
    foreach ($name in $old.Keys) {
        Copy-Verified (Package-Path $target $name) (Package-Path $backup $name) $old[$name]
    }
    Verify-Files $backup $old
    foreach ($name in $new.Keys) {
        Copy-Verified (Package-Path $newRoot $name) (Package-Path $target $name) $new[$name]
        $changed.Add($name)
    }
    foreach ($name in $old.Keys) {
        if (!$new.ContainsKey($name)) {
            [IO.File]::Delete((Package-Path $target $name))
            $changed.Add($name)
        }
    }
    Verify-Files $target $new
    try { Remove-Item -LiteralPath $fresh -Recurse -Force }
    catch { Write-Warning "临时解压目录清理失败：$($_.Exception.Message)" }
    Start-Manager
    Wait-NewPanel
    $exitCode = 0
    # 先结束本事务拥有的清理，再把 success 作为最后一步发布；
    # 新面板在此期间看到 restarting 且脚本仍存活，更新动作和存储清理都会暂退。
    try { [IO.File]::Delete([IO.Path]::Combine($updates, 'pending.json')) }
    catch { Write-Warning "待安装登记清理失败：$($_.Exception.Message)" }
    Write-Result 'success' '更新完成，新版面板已就绪'
    $exitCode = 0
} catch {
    if ($exitCode -eq 0) {
        # 新面板已经确认就绪；结果登记失败不能触发回滚或杀掉新版本。
        $exitCode = 1
        try { Write-Result 'failed' "新版已启动，但完成结果写入失败：$($_.Exception.Message)" }
        catch { Write-Host "完成结果写入失败：$($_.Exception.Message)" }
    } else {
        $reason = $_.Exception.Message
        $phase = 'failed'
        try {
            if ($changed.Count) {
                Stop-OurProcesses
                Restore-Original
                $phase = 'rolled_back'
                $reason += '；已回滚并校验原版本'
            }
            if ($restart) { Start-Manager }
        } catch {
            $reason += "；恢复或重启失败：$($_.Exception.Message)。请检查 $log"
        }
        Write-Result $phase $reason
    }
} finally { Stop-Transcript -ErrorAction SilentlyContinue | Out-Null }
exit $exitCode
"""
