# start-gui.ps1 — 以 GUI 方式启动 IDA Pro（带目标文件），并确认 MCP 插件已监听 127.0.0.1:13337
#
# 用法:
#   powershell -File "start-gui.ps1" -Path "C:\目标.exe"
#   powershell -File "start-gui.ps1" -Path "C:\目标.exe" -NoMcpWait
#   powershell -File "start-gui.ps1" -Path "C:\目标.exe" -McpTimeoutSeconds 90
#
# 输出约定（与 start.ps1 / open.ps1 风格一致）:
#   OK:gui_started:<target>:<pid>:[mcp_port=13337]
#   WARN:gui_busy:13337
#   ERR:ida_not_found
#   ERR:no_path
#   ERR:launch_failed:<message>
#
# 说明:
#   - 仅启动/附加 IDA GUI；不杀任何已有 ida.exe 进程。
#   - 13337 已被占用时视为 GUI 插件或 headless supervisor 已在线，输出 WARN:gui_busy。
#   - 默认等待 IDA Output 面板中的 MCP 插件（idapro HTTP server）开始监听 13337，最长 60 秒。
#     若插件未装或未启用，IDA 仍能正常打开样本；可用 -NoMcpWait 跳过等待。

param(
    [Parameter(Mandatory = $true)]
    [string]$Path,

    [switch]$NoMcpWait,

    [int]$McpTimeoutSeconds = 60
)

$ErrorActionPreference = 'Stop'
$McpPort = 13337

# --- 1. 定位 IDA GUI 可执行文件 ---
function Resolve-IdaExe {
    $candidates = @()

    if ($env:IDADIR) {
        $candidates += (Join-Path $env:IDADIR 'ida.exe')
        # 不同版本目录名可能不同（ida64.exe 仅 64 位版；旧版可能是 ida.exe）
        $candidates += (Join-Path $env:IDADIR 'ida64.exe')
    }

    # 便携版桌面路径（ida-reverse 常见布局）
    $desktop = [Environment]::GetFolderPath('Desktop')
    $candidates += (Join-Path $desktop 'IDA-Portable\ida64.exe')
    $candidates += (Join-Path $desktop 'IDA-Portable\ida.exe')
    $candidates += (Join-Path (Join-Path $env:USERPROFILE 'Tools') 'ida\ida64.exe')
    $candidates += (Join-Path (Join-Path $env:USERPROFILE 'Tools') 'ida\ida.exe')

    # 常见安装路径
    $candidates += 'C:\Program Files\IDA Pro\ida64.exe'
    $candidates += 'C:\Program Files\IDA Pro\ida.exe'
    $candidates += (Join-Path $env:ProgramFiles 'IDA Pro\ida64.exe')

    # PATH 搜索
    $found = $null
    foreach ($c in $candidates) {
        if ($c -and (Test-Path -LiteralPath $c)) { $found = $c; break }
    }
    if (-not $found) {
        foreach ($name in @('ida64.exe', 'ida.exe')) {
            $cmd = Get-Command $name -ErrorAction SilentlyContinue
            if ($cmd) { $found = $cmd.Source; break }
        }
    }
    return $found
}

$target = $Path
if (-not (Test-Path -LiteralPath $target)) {
    Write-Host "ERR:no_target:$target"
    exit 1
}
$target = (Resolve-Path -LiteralPath $target).Path

$idaExe = Resolve-IdaExe
if (-not $idaExe) {
    Write-Host "ERR:ida_not_found"
    exit 2
}

# --- 2. 若 13337 已被监听，则视为已有 MCP 在线（GUI 插件或 supervisor） ---
$listener = Get-NetTCPConnection -LocalPort $McpPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
if ($listener) {
    $owner = Get-Process -Id $listener.OwningProcess -ErrorAction SilentlyContinue
    $ownerName = if ($owner) { $owner.ProcessName } else { 'unknown' }
    Write-Host "WARN:gui_busy:$McpPort ($ownerName)"
    exit 0
}

# --- 3. 启动 IDA GUI（把样本作为命令行参数传入；IDA 会直接打开它） ---
$argList = @('-A')  # -A 以“自动分析”方式打开；交互分析可去掉
# 保持 -A 可选项：若用户希望 GUI 交互，可改为不加 -A。当前默认用 -A 保证可被后续 open.ps1 直接复用。
# 说明: 传 -A 后 IDA 会做初步自动分析，MCP 插件加载后即可通过 13337 提供服务。

Write-Host "INFO:launching:$($idaExe)"
Write-Host "INFO:target:$target"

$proc = Start-Process -FilePath $idaExe -ArgumentList @($argList) + @('"'+$target+'"') -PassThru
Write-Host "INFO:pid:$($proc.Id)"

# 防止路径被当作子参数（IDA 接受单个文件路径即可）
# 上面 ArgumentList 里已对 $target 加引号；Start-Process 会对数组做简单拼接，必要时改用 -ArgumentList "$argList `"$target`""
# 若 -PassThru 取不到 pid（某些 64 位场景），回退到 Get-Process
if (-not $proc) {
    $proc = Get-Process -Name (Split-Path $idaExe -Leaf -NoExtension) -ErrorAction SilentlyContinue |
        Sort-Object StartTime -Descending | Select-Object -First 1
}
if (-not $proc) {
    Write-Host "ERR:launch_failed:no_process"
    exit 3
}

# --- 4. 等待 MCP 插件监听 13337（可选） ---
if ($NoMcpWait) {
    Write-Host "OK:gui_started:$(Split-Path $target -Leaf):$($proc.Id)"
    exit 0
}

$deadline = [DateTime]::Now.AddSeconds($McpTimeoutSeconds)
$started = [DateTime]::Now
while ([DateTime]::Now -lt $deadline) {
    $listen = Get-NetTCPConnection -LocalPort $McpPort -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($listen) {
        $owner = Get-Process -Id $listen.OwningProcess -ErrorAction SilentlyContinue
        $ownerName = if ($owner) { $owner.ProcessName } else { 'unknown' }
        if (($ownerName -match 'ida') -or ($ownerName -match 'python')) {
            Write-Host "OK:gui_started:$(Split-Path $target -Leaf):$($proc.Id):mcp_port=$McpPort ($ownerName)"
            exit 0
        }
    }
    Start-Sleep -Seconds 2
}

# 超时：IDA 已启动，MCP 插件可能未启用；给用户可操作的下一步
Write-Host "WARN:mcp_wait_timeout:$McpPort"
Write-Host "HINT:检查 IDA Output 面板是否出现 [MCP] ... port=13337；若未出现，确认已安装 idapro 插件并选择 Streamable HTTP + Global + 客户端"
Write-Host "HINT:也可稍后手动在 IDA 里打开样本后，再用 start.ps1 / open.ps1 走 headless 链路（若 license 允许）"
exit 0
