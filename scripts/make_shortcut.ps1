# Ярлык «Монитор» на рабочем столе: запускает scripts\monitor.cmd в свёрнутом окне, сайт открывается в браузере.
$root = Split-Path -Parent $PSScriptRoot
$desktop = [Environment]::GetFolderPath("Desktop")
$shell = New-Object -ComObject WScript.Shell
$link = $shell.CreateShortcut((Join-Path $desktop "Монитор.lnk"))
$link.TargetPath = Join-Path $root "scripts\monitor.cmd"
$link.WorkingDirectory = $root
$link.WindowStyle = 7  # свёрнуто
$link.IconLocation = "$env:SystemRoot\System32\shell32.dll,13"
$link.Description = "Монитор: сайт и автообновление источников"
$link.Save()
Write-Output "Ярлык создан: $(Join-Path $desktop 'Монитор.lnk')"
