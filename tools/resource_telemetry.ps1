param([string]$Out = "d:\AI\AUTOlive\log\resource_telemetry.csv", [int]$IntervalSec = 30, [int]$MinWsMB = 200, [int]$MinGpuMB = 50)
$ErrorActionPreference = 'SilentlyContinue'
function Get-Tag($p) {
  $c = [string]$p.CommandLine
  if ($c -match 'realtime_serve\.main') { 'realface_serve' }
  elseif ($c -match 'camera_daemon') { 'cam_daemon' }
  elseif ($c -match 'fastrag-python|server\.py') { 'fastrag' }
  elseif ($c -match 'webui\.py') { 'webui' }
  elseif ($c -match 'main\.py') { 'main_gsv' }
  elseif ($c -match '--type=gpu-process') { 'webview_gpu' }
  elseif ($c -match '--type=renderer') { 'webview_renderer' }
  elseif ($p.Name -eq 'msedgewebview2.exe') { 'webview_other' }
  else { $p.Name }
}
function Get-Mem($path) {
  $t = 0.0; foreach ($s in (Get-Counter $path).CounterSamples) { $t += $s.CookedValue }
  return [math]::Round($t / 1MB)
}
if (-not (Test-Path $Out)) {
  New-Item -ItemType Directory -Force (Split-Path $Out) | Out-Null
  'time,kind,tag,pid,name,ws_mb,private_mb,gpu_dedicated_mb,gpu_shared_mb,standby_mb,modified_mb,sys_gpu_dedicated_mb,sys_gpu_shared_mb' | Set-Content $Out -Encoding UTF8
}
while ($true) {
  $ts = Get-Date -Format 'yyyy-MM-dd HH:mm:ss'
  $ded = @{}; $sh = @{}
  foreach ($s in (Get-Counter '\GPU Process Memory(*)\Dedicated Usage').CounterSamples) { if ($s.InstanceName -match 'pid_(\d+)_') { $ded[[int]$Matches[1]] += $s.CookedValue } }
  foreach ($s in (Get-Counter '\GPU Process Memory(*)\Shared Usage').CounterSamples) { if ($s.InstanceName -match 'pid_(\d+)_') { $sh[[int]$Matches[1]] += $s.CookedValue } }
  $lines = foreach ($p in Get-CimInstance Win32_Process) {
    $ws = $p.WorkingSetSize / 1MB
    $d = [double]$ded[[int]$p.ProcessId]
    if ($ws -lt $MinWsMB -and ($d / 1MB) -lt $MinGpuMB) { continue }
    $s2 = [double]$sh[[int]$p.ProcessId]
    "$ts,P,$(Get-Tag $p),$($p.ProcessId),$($p.Name),$([math]::Round($ws)),$([math]::Round($p.PrivatePageCount / 1MB)),$([math]::Round($d / 1MB)),$([math]::Round($s2 / 1MB)),,,,"
  }
  $os = Get-CimInstance Win32_OperatingSystem
  $inuse = [math]::Round(($os.TotalVisibleMemorySize - $os.FreePhysicalMemory) / 1KB)
  $lines += "$ts,S,SYSTEM,,,$inuse,$(Get-Mem '\Memory\Committed Bytes'),,,$(Get-Mem '\Memory\Standby Cache Normal Priority Bytes'),$(Get-Mem '\Memory\Modified Page List Bytes'),$(Get-Mem '\GPU Adapter Memory(*)\Dedicated Usage'),$(Get-Mem '\GPU Adapter Memory(*)\Shared Usage')"
  Add-Content $Out $lines -Encoding UTF8
  Start-Sleep $IntervalSec
}
