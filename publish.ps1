# 一键发布到 GitHub
#
# 用法：右键「使用 PowerShell 运行」，或在终端里执行
#   .\publish.ps1 -Zip D:\小米OCR便携版.zip -User 你的GitHub用户名
#
# 脚本会：
#   1. 用你的 Personal Access Token 创建仓库（已存在则复用）
#   2. 提交 src/ docs/ build/ 等源码并推送
#   3. 创建 Release v1.0.0，并把便携包作为附件上传
#
# Token 权限只需要 repo（私有库）或 public_repo（公开库）。
# Token 只在本次运行的内存里使用，不写入磁盘、不写进 .git/config。

param(
  [Parameter(Mandatory = $true)][string]$User,
  [string]$Token,
  [string]$Repo = 'xiaomi-ocr-portable',
  [string]$Zip = 'D:\小米OCR便携版.zip',
  [string]$Tag = 'v1.0.0',
  [switch]$Private,
  [string]$AuthorName = 'xiaomi-ocr',
  [string]$AuthorEmail = 'xiaomi-ocr@users.noreply.github.com'
)

$ErrorActionPreference = 'Stop'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch { }

if (-not $Token) {
  $sec = Read-Host -AsSecureString '粘贴 GitHub Token（输入时不显示）'
  $Token = [Runtime.InteropServices.Marshal]::PtrToStringAuto(
    [Runtime.InteropServices.Marshal]::SecureStringToBSTR($sec))
}
if (-not (Test-Path $Zip)) { throw "找不到安装包：$Zip" }

$api = 'https://api.github.com'
$headers = @{
  Authorization          = "token $Token"
  'User-Agent'           = 'xiaomi-ocr-publish'
  Accept                 = 'application/vnd.github+json'
  'X-GitHub-Api-Version' = '2022-11-28'
}

# ---- 1. 仓库 ----
Write-Host "[1/4] 检查仓库 $User/$Repo …"
$repoUrl = "$api/repos/$User/$Repo"
try {
  $r = Invoke-RestMethod -Uri $repoUrl -Headers $headers -Method Get
  Write-Host "      已存在：$($r.html_url)"
} catch {
  Write-Host '      创建中…'
  $body = @{
    name        = $Repo
    description = '小米 OCR 本地客户端：票据/表格离线识别，Windows 便携版'
    private     = [bool]$Private
    has_issues  = $true
  } | ConvertTo-Json
  $r = Invoke-RestMethod -Uri "$api/user/repos" -Headers $headers -Method Post -Body $body -ContentType 'application/json'
  Write-Host "      已创建：$($r.html_url)"
}

# ---- 2. 提交 ----
Write-Host '[2/4] 提交源码 …'
# git 往 stderr 写 warning，Stop 模式下会被当作终止错误
$prevEap = $ErrorActionPreference
$ErrorActionPreference = 'SilentlyContinue'
$root = $PSScriptRoot
Push-Location $root
try {
  if (-not (Test-Path '.git')) { git init -b main 2>&1 | Out-Null }
  git config user.name  $AuthorName
  git config user.email $AuthorEmail
  git add -A 2>&1 | Out-Null
  $dirty = git status --porcelain
  if ($dirty) { git commit -m '小米 OCR 本地客户端：便携包、源码与打包脚本' 2>&1 | Out-Null }
  $remotes = @(git remote)
  if ($remotes -contains 'origin') { git remote remove origin 2>&1 | Out-Null }
  git remote add origin "https://github.com/$User/$Repo.git" 2>&1 | Out-Null
} finally {
  Pop-Location
}

# ---- 3. 推送（token 只出现在这一次命令的 URL 里，不落盘）----
Write-Host '[3/4] 推送 …'
Push-Location $root
try {
  git push "https://x-access-token:$Token@github.com/$User/$Repo.git" "HEAD:refs/heads/main" 2>&1 |
    Where-Object { $_ -notmatch 'x-access-token' } | Write-Host
  $pushExit = $LASTEXITCODE
} finally {
  Pop-Location
  $ErrorActionPreference = $prevEap
}
if ($pushExit -ne 0) { throw '推送失败' }

# ---- 4. Release + 附件 ----
Write-Host "[4/4] 创建 Release $Tag 并上传安装包（约 500MB，视网速 1~10 分钟）…"
$relBody = @{
  tag_name = $Tag
  name     = "小米 OCR 本地客户端 $Tag"
  body     = @'
Windows 便携版，解压后双击 `启动.bat` 即可使用。

- 首次运行会下载识别模型（约 1.8GB），之后完全离线
- 自带 CPU 版 Ollama；装了官方 Ollama 会自动改用显卡
- 详见仓库 README
'@
  draft    = $false
} | ConvertTo-Json

$rel = $null
try {
  $rel = Invoke-RestMethod -Uri "$api/repos/$User/$Repo/releases/tags/$Tag" -Headers $headers -Method Get
} catch {
  $rel = Invoke-RestMethod -Uri "$api/repos/$User/$Repo/releases" -Headers $headers -Method Post `
    -Body $relBody -ContentType 'application/json'
}

$name = 'xiaomi-ocr-portable.zip'
try {
  Invoke-RestMethod -Uri "$api/repos/$User/$Repo/releases/$($rel.id)/assets" -Headers $headers -Method Get | Out-Null
} catch { }

Write-Host "      上传 $Zip …"
$uploadUrl = "https://uploads.github.com/repos/$User/$Repo/releases/$($rel.id)/assets?name=$name"
# curl 会流式上传，不会把 500MB 读进内存
& curl.exe -sS -X POST -H "Authorization: token $Token" -H "Content-Type: application/zip" `
  --data-binary "@$Zip" $uploadUrl | Out-Null
if ($LASTEXITCODE -ne 0) { throw '附件上传失败' }

Write-Host ''
Write-Host "完成：https://github.com/$User/$Repo/releases/tag/$Tag"
Write-Host '提醒：发布完成后建议到 GitHub 设置里把这次用的 token 删掉，需要时再建新的。'
