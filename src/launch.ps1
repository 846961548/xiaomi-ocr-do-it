# 小米 OCR 本地客户端 —— 便携版启动器（由 启动.bat 调用）
# 所有识别都在本机完成：图片只发给本机的 Ollama（127.0.0.1），不连接任何外部服务。
param([switch]$NoBrowser)
$ErrorActionPreference = 'Continue'
$root = $PSScriptRoot
$port = if ($env:XIAOMI_CLIENT_PORT) { [int]$env:XIAOMI_CLIENT_PORT } else { 8791 }

function Say($msg) { Write-Host $msg }

Say '============================================================'
Say ' 小米 OCR 本地客户端（便携版）'
Say ' - 识别全部在本机完成，不连接任何外部服务器'
Say (' - 页面地址：http://127.0.0.1:{0}/' -f $port)
Say '============================================================'

# ---- 1. 自带的 Python 与识别管线 ----
$py = Join-Path $root 'python\python.exe'
$repo = Join-Path $root 'pipeline'
$server = Join-Path $root 'app\server.py'
if (-not (Test-Path $py)) {
  Say '[错误] 缺少 python\ 目录，压缩包可能没解压完整。'
  Read-Host '按回车退出'; exit 1
}
if (-not (Test-Path (Join-Path $repo 'skills\xiaomi-ocr\mcp_ocr_server.py'))) {
  Say '[错误] 缺少 pipeline\ 目录，压缩包可能没解压完整。'
  Read-Host '按回车退出'; exit 1
}
$env:XIAOMI_OCR_REPO = $repo

# ---- 2. 本地推理服务（Ollama） ----
function Test-Port {
  param([int]$Port, [int]$TimeoutMs = 400)
  $client = New-Object Net.Sockets.TcpClient
  try {
    $iar = $client.BeginConnect('127.0.0.1', $Port, $null, $null)
    if (-not $iar.AsyncWaitHandle.WaitOne($TimeoutMs)) { return $false }
    $client.EndConnect($iar)
    return $true
  } catch { return $false } finally { $client.Close() }
}

$ollamaExe = $null
$usingBundled = $false
$ollamaOk = $false
try { $v = Invoke-RestMethod 'http://127.0.0.1:11434/api/version' -TimeoutSec 2; $ollamaOk = $true } catch { }

if (-not $ollamaOk) {
  Say '本地推理服务没在跑，尝试启动…'
  $ollamaExe = $null
  $usingBundled = $false
  foreach ($c in @(
      (Join-Path $env:LOCALAPPDATA 'Programs\Ollama\ollama.exe'),
      (Join-Path $env:ProgramFiles 'Ollama\ollama.exe'),
      (Join-Path $root 'ollama\ollama.exe'))) {
    if (Test-Path $c) { $ollamaExe = $c; break }
  }
  if (-not $ollamaExe) {
    $cmd = Get-Command ollama.exe -ErrorAction SilentlyContinue
    if ($cmd) { $ollamaExe = $cmd.Source }
  }
  if ($ollamaExe -eq (Join-Path $root 'ollama\ollama.exe')) { $usingBundled = $true }
  if ($ollamaExe) {
    if ($usingBundled) { Say '用包里自带的 Ollama（CPU 版）启动…' }
    Start-Process -FilePath $ollamaExe -ArgumentList 'serve' -WindowStyle Minimized
    $env:OLLAMA_EXE = $ollamaExe
  } else {
    Say ''
    Say '[错误] 这台电脑还没装 Ollama。'
    Say '       1) 打开 https://ollama.com/download/windows 下载并安装'
    Say '       2) 装好后重新双击「启动.bat」，本程序会自动下载识别模型'
    Read-Host '按回车退出'; exit 1
  }
  for ($i = 0; $i -lt 40; $i++) {
    Start-Sleep -Milliseconds 500
    try { $v = Invoke-RestMethod 'http://127.0.0.1:11434/api/version' -TimeoutSec 2; $ollamaOk = $true; break } catch { }
  }
  if (-not $ollamaOk) {
    Say '[错误] Ollama 没能启动，请手动运行一次 Ollama 后再双击启动.bat。'
    Read-Host '按回车退出'; exit 1
  }
}
Say "本地推理服务已就绪（version $($v.version)）。"
if ($usingBundled) {
  Say '（当前用的是包内自带的 CPU 版，识别会慢一些；装了官方 Ollama 会自动改用显卡。）'
}

# ---- 3. 模型是否已下载（第一次用需要联网拉一次，约 1.8GB）----
$model = 'longwayxu/xiaomi-ocr-0:bf16'
$have = $false
try {
  $tags = Invoke-RestMethod 'http://127.0.0.1:11434/api/tags' -TimeoutSec 5
  foreach ($m in $tags.models) {
    if ($m.name -eq $model -or $m.name -eq ($model + ':latest')) { $have = $true; break }
  }
} catch { }

if (-not $have) {
  Say ''
  Say "第一次使用需要下载识别模型 $model（约 1.8GB，仅此一次，之后全离线）。"
  $ans = Read-Host '现在下载吗？(Y/n)'
  if ($ans -eq 'n' -or $ans -eq 'N') { Say '已取消。'; Read-Host '按回车退出'; exit 1 }
  $cmd = Get-Command ollama.exe -ErrorAction SilentlyContinue
  $exe = if ($cmd) { $cmd.Source } elseif ($ollamaExe) { $ollamaExe } elseif ($env:OLLAMA_EXE) { $env:OLLAMA_EXE } else { 'ollama' }
  Say '开始下载，请耐心等待（进度条会刷在这个窗口里）…'
  & $exe pull $model
  if ($LASTEXITCODE -ne 0) {
    Say '[错误] 模型下载失败，检查网络后重试。'
    Read-Host '按回车退出'; exit 1
  }
}

# ---- 4. 本地网页服务：端口已占用就不再开第二个 ----
if (Test-Port -Port $port) {
  Say '服务已在运行，直接打开页面。'
} else {
  Say '启动本地网页服务…'
  $runtime = Join-Path $root 'app\runtime'
  if (-not (Test-Path $runtime)) { New-Item -ItemType Directory -Path $runtime -Force | Out-Null }
  $outLog = Join-Path $runtime 'server.out.log'
  $errLog = Join-Path $runtime 'server.err.log'
  $cmdLine = 'title 小米OCR服务 && "' + $py + '" "' + $server + '" >> "' + $outLog + '" 2>> "' + $errLog + '"'
  Start-Process -FilePath 'cmd.exe' -ArgumentList ('/c ' + $cmdLine) -WorkingDirectory (Join-Path $root 'app') -WindowStyle Minimized
}

$ready = $false
for ($i = 0; $i -lt 120; $i++) {
  if (Test-Port -Port $port) { $ready = $true; break }
  Start-Sleep -Milliseconds 500
}
if (-not $ready) {
  Say ''
  Say '[错误] 本地服务没能起来。下面是日志最后几行：'
  Say '------------------------------------------------------------'
  if (Test-Path $errLog) { Get-Content $errLog -Tail 25 | ForEach-Object { Say $_ } }
  if (Test-Path $outLog) { Get-Content $outLog -Tail 10 | ForEach-Object { Say $_ } }
  Say '------------------------------------------------------------'
  Read-Host '按回车退出'; exit 1
}

# ---- 5. 用 Edge 应用窗口打开（没有 Edge 就用默认浏览器）----
$edge = Join-Path ${env:ProgramFiles(x86)} 'Microsoft\Edge\Application\msedge.exe'
if (-not (Test-Path $edge)) { $edge = Join-Path $env:ProgramFiles 'Microsoft\Edge\Application\msedge.exe' }
if ($NoBrowser) {
  Say "（测试模式：不打开浏览器，请手动访问 http://127.0.0.1:$port/）"
} elseif (Test-Path $edge) {
  Start-Process -FilePath $edge -ArgumentList "--app=http://127.0.0.1:$port/", '--window-size=1520,960'
} else {
  Start-Process "http://127.0.0.1:$port/"
}

Say ''
Say '已启动。关掉任务栏里最小化的「小米OCR服务」窗口即可停止服务。'
Start-Sleep -Seconds 3
