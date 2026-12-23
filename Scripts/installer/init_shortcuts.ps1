# AUTOlive 快捷方式初始化脚本（④安装器化批 4a）
#
# 用途：创建「桌面」「开始菜单」「诊断模式」三个快捷方式（幂等可重入，重复运行覆盖）。
# 用法（安装根 = 解压目录，本脚本位于安装根下）：
#     右键"使用 PowerShell 运行"  或
#     powershell -ExecutionPolicy Bypass -File .\init_shortcuts.ps1
# 诊断模式：runtime312\python.exe webui.py 源码链回退启动（与主程序共用配置/模型），
#           窗口最小化（WindowStyle=7）——native 窗口异常时的可观测回退（native CEO 4.2）。

$ErrorActionPreference = "Stop"

# 安装根 = 本脚本所在目录（init_shortcuts.ps1 随 build_dist ROOT_FILES 平铺到包根）
$Root = $PSScriptRoot
if (-not $Root) { $Root = Split-Path -Parent $MyInvocation.MyCommand.Path }
$Exe = Join-Path $Root "AUTOlive.exe"
$Icon = Join-Path $Root "logo.ico"

if (-not (Test-Path $Exe)) {
    Write-Host "[FAIL] 未找到 $Exe —— 请把本脚本放在安装根目录（与 AUTOlive.exe 同级）后运行。" -ForegroundColor Red
    exit 1
}

$WSH = New-Object -ComObject WScript.Shell
$Desktop = [Environment]::GetFolderPath("Desktop")
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\AUTOlive"
if (-not (Test-Path $StartMenuDir)) { New-Item -ItemType Directory -Path $StartMenuDir | Out-Null }

function New-AUTOliveShortcut([string]$Path, [string]$Target, [string]$Args, [int]$WindowStyle) {
    # CreateShortcut 对已存在的 .lnk 是覆盖语义 → 幂等
    $lnk = $WSH.CreateShortcut($Path)
    $lnk.TargetPath = $Target
    if ($Args) { $lnk.Arguments = $Args }
    $lnk.WorkingDirectory = $Root
    if (Test-Path $Icon) { $lnk.IconLocation = $Icon }
    $lnk.WindowStyle = $WindowStyle   # 1=正常 7=最小化
    $lnk.Save()
    Write-Host "[OK] $Path"
}

# 1) 桌面快捷方式（主程序，独立窗口）
New-AUTOliveShortcut -Path (Join-Path $Desktop "AUTOlive.lnk") `
    -Target $Exe -Args "" -WindowStyle 1

# 2) 开始菜单快捷方式（主程序）
New-AUTOliveShortcut -Path (Join-Path $StartMenuDir "AUTOlive.lnk") `
    -Target $Exe -Args "" -WindowStyle 1

# 3) 诊断模式快捷方式（最小化控制台：diagnostic_mode.bat 先准备捆绑 runtime/ffmpeg
#    环境再拉起源码链 webui.py——直接调 python.exe 会缺 PATH，干净装机拿不到 ffmpeg）
$DiagBat = Join-Path $Root "diagnostic_mode.bat"
if (Test-Path $DiagBat) {
    New-AUTOliveShortcut -Path (Join-Path $StartMenuDir "AUTOlive 诊断模式.lnk") `
        -Target $DiagBat -Args "" -WindowStyle 7
    New-AUTOliveShortcut -Path (Join-Path $Desktop "AUTOlive 诊断模式.lnk") `
        -Target $DiagBat -Args "" -WindowStyle 7
} else {
    Write-Host "[SKIP] diagnostic_mode.bat 不在位（非标准安装布局），跳过诊断模式快捷方式。"
}

Write-Host "[DONE] 快捷方式初始化完成（幂等：可重复运行）。"
