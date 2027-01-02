<# 停止 PigHoush Chat Studio：只结束本工具目录下的进程，别的工具与系统 python 一律不碰。
   正常情况下关掉启动窗口即退出；这份脚本用于「窗口已关但进程残留」或「后台拉起后要收掉」。
   判定口径：可执行文件路径位于本工具目录下（读 config.json 的端口只用于报告与释放核对，
   不按命令行匹配，避免误伤只是读到本目录的其它进程）。 #>
param([switch]$DryRun)

$ErrorActionPreference = 'SilentlyContinue'
$root = Split-Path -Parent $PSScriptRoot
$rootNorm = $root.TrimEnd('\') + '\'
$tool = 'PigHoush Chat Studio'

Write-Host "== 停止 $tool ==" -ForegroundColor Cyan
Write-Host "  目录：$root"

function Close-AppWindow {
  $profileDir = Join-Path $root 'data\app-window'
  try {
    $wins = @(Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
      ($_.Name -eq 'msedge.exe' -or $_.Name -eq 'chrome.exe') -and $_.CommandLine -and $_.CommandLine -like "*$profileDir*"
    })
    foreach ($w in $wins) {
      try { Stop-Process -Id $w.ProcessId -Force -ErrorAction SilentlyContinue } catch { }
    }
    if ($wins.Count -gt 0) {
      Write-Host ("关闭独立窗口（进程 " + (($wins | ForEach-Object { $_.ProcessId }) -join ',') + "）")
    }
  } catch { }
}

# 端口：config.json 的 port / app.port / server.port 取其一；取不到就只按进程路径判定
$port = 0
$cfgPath = Join-Path $root 'config.json'
if (Test-Path -LiteralPath $cfgPath) {
  try {
    $cfg = Get-Content -Raw -LiteralPath $cfgPath -Encoding UTF8 | ConvertFrom-Json
    if ($cfg.port) { $port = [int]$cfg.port }
    elseif ($cfg.app -and $cfg.app.port) { $port = [int]$cfg.app.port }
    elseif ($cfg.server -and $cfg.server.port) { $port = [int]$cfg.server.port }
  } catch { }
}
if ($port -gt 0) { Write-Host "  端口：$port（来自 config.json）" }
else { Write-Host "  端口：config.json 未给出，只按进程路径判定" }

function Get-Tree {
  @(Get-CimInstance Win32_Process | Where-Object {
    $_.ExecutablePath -and ([string]$_.ExecutablePath).StartsWith($rootNorm, [System.StringComparison]::OrdinalIgnoreCase)
  })
}

$procs = Get-Tree
if ($procs.Count -eq 0) {
  Close-AppWindow
  Write-Host "  $tool 没有在跑：本工具目录下没有存活进程。" -ForegroundColor Green
  exit 0
}

$listenPids = @()
if ($port -gt 0) {
  $listenPids = @(Get-NetTCPConnection -LocalPort $port -State Listen | Select-Object -ExpandProperty OwningProcess -Unique)
}

Write-Host "  找到 $($procs.Count) 个进程："
foreach ($p in $procs) {
  $mark = ''
  if ($listenPids -contains $p.ProcessId) { $mark = "   <- 监听 $port" }
  Write-Host ("    PID {0}  {1}{2}" -f $p.ProcessId, (Split-Path -Leaf $p.ExecutablePath), $mark)
}

if ($DryRun) {
  Write-Host "  [DryRun] 只列不动。" -ForegroundColor Yellow
  exit 0
}

# 先礼后兵：先普通结束，等 2 秒，剩下的强制结束
foreach ($p in $procs) { Stop-Process -Id $p.ProcessId -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
foreach ($p in (Get-Tree)) { Stop-Process -Id $p.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Milliseconds 500
Close-AppWindow

$still = Get-Tree
if ($still.Count -gt 0) {
  Write-Host "  还有 $($still.Count) 个进程没结束（权限不足或正在收尾）：" -ForegroundColor Red
  foreach ($p in $still) { Write-Host ("    PID {0}  {1}" -f $p.ProcessId, (Split-Path -Leaf $p.ExecutablePath)) -ForegroundColor Red }
  exit 1
}

if ($port -gt 0) {
  if (@(Get-NetTCPConnection -LocalPort $port -State Listen).Count -gt 0) {
    Write-Host "  进程已结束，但 $port 仍有监听（应是别的程序占用）。" -ForegroundColor Yellow
    exit 1
  }
  Write-Host "  已结束，端口 $port 已释放。" -ForegroundColor Green
} else {
  Write-Host "  已结束。" -ForegroundColor Green
}
exit 0