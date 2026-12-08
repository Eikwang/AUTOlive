# AUTOlive 发行包分卷合并校验脚本（装机端）
# 用法：.\merge_volumes.ps1 [-ZipName AUTOlive-1.0.0-portable] [-OutDir .]
# 功能：按 <ZipName>.volumes.json 的卷清单合并→逐卷 SHA-256 校验→还原原 zip
# 校验失败时精确定位损坏卷并提示重下。

param(
    [string]$ZipName = "",
    [string]$OutDir = "."
)

$ErrorActionPreference = "Stop"
$OutDir = (Resolve-Path $OutDir).Path

if (-not $ZipName) {
    $vm = Get-ChildItem -Path $OutDir -Filter "*.volumes.json" | Select-Object -First 1
    if (-not $vm) {
        Write-Host "[FAIL] 未找到 .volumes.json——请确认分卷与清单在同一目录，或用 -ZipName 指定。" -ForegroundColor Red
        exit 1
    }
    $ZipName = ($vm.BaseName -replace '[.]volumes$', '')
}

$manifestPath = Join-Path $OutDir "$ZipName.volumes.json"
if (-not (Test-Path $manifestPath)) {
    Write-Host "[FAIL] 清单缺失: $manifestPath" -ForegroundColor Red
    exit 1
}
$manifest = Get-Content $manifestPath -Raw | ConvertFrom-Json

Write-Host "[merge] $ZipName：$($manifest.volumes.Count) 卷，总 $($manifest.zip_bytes / 1e9) GB"

function Get-Sha256([string]$Path) {
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $stream = [System.IO.File]::OpenRead($Path)
        try { return ([BitConverter]::ToString($sha.ComputeHash($stream)) -replace "-", "").ToLower() }
        finally { $stream.Dispose() }
    } finally { $sha.Dispose() }
}

# 1) 逐卷校验
$bad = @()
foreach ($vol in $manifest.volumes) {
    $p = Join-Path $OutDir $vol.volume
    if (-not (Test-Path $p)) {
        Write-Host "[FAIL] 卷缺失: $($vol.volume)" -ForegroundColor Red
        $bad += $vol.volume
        continue
    }
    Write-Host "[check] $($vol.volume) ..." -NoNewline
    $actual = Get-Sha256 $p
    if ($actual -eq $vol.sha256) {
        Write-Host " OK" -ForegroundColor Green
    } else {
        Write-Host " SHA-256 不匹配（损坏）" -ForegroundColor Red
        $bad += $vol.volume
    }
}
if ($bad.Count -gt 0) {
    Write-Host "[FAIL] 以下卷损坏或缺失，请重新下载后重跑本脚本：" -ForegroundColor Red
    $bad | ForEach-Object { Write-Host "  - $_" }
    exit 1
}

# 2) 合并还原 zip
$zipPath = Join-Path $OutDir "$($manifest.zip).merging"
if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
$out = [System.IO.File]::Create($zipPath)
try {
    foreach ($vol in $manifest.volumes) {
        $in = [System.IO.File]::OpenRead((Join-Path $OutDir $vol.volume))
        try { $in.CopyTo($out) } finally { $in.Dispose() }
    }
} finally { $out.Dispose() }

# 3) 还原后整体校验
Write-Host "[check] 合并后整体 SHA-256 ..." -NoNewline
$actual = Get-Sha256 $zipPath
if ($actual -ne $manifest.zip_sha256) {
    Write-Host " 不匹配！" -ForegroundColor Red
    exit 1
}
Write-Host " OK" -ForegroundColor Green

# 4) 定名完成
$final = Join-Path $OutDir $manifest.zip
Move-Item $zipPath $final -Force
Write-Host "[merge][OK] $final 就绪。解压（Win10+ 内置 tar，解压到短根路径如 C:\AUTOlive）：" -ForegroundColor Green
Write-Host "    tar.exe -xf `"$final`" -C C:\"
