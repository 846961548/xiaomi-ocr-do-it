# Create a desktop shortcut for this client (ASCII-only source: Windows PowerShell 5.1
# reads .ps1 as ANSI when the file has no BOM, so no Chinese literals here).
$ErrorActionPreference = "Stop"

$client = Split-Path -Parent $MyInvocation.MyCommand.Path
$target = Get-ChildItem -LiteralPath $client -Filter *.bat | Select-Object -First 1 -ExpandProperty FullName
if (-not $target) { throw "No .bat launcher found in $client" }

$desktop = [Environment]::GetFolderPath("Desktop")
$name = [string][char]0x5C0F + [char]0x7C73 + " OCR.lnk"   # Xiao Mi OCR.lnk
$link = Join-Path $desktop $name

$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = $target
$shortcut.WorkingDirectory = $client
$shortcut.IconLocation = "$env:SystemRoot\System32\shell32.dll,70"
$shortcut.Description = "Local OCR client (offline)"
$shortcut.WindowStyle = 7
$shortcut.Save()

Write-Output ("Created: " + $link)
