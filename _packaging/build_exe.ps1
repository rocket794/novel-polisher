# build_exe.ps1 - rebuilds NovelPolisher.exe from the live v4 sources (read-only on live files).
# Usage:  powershell -ExecutionPolicy Bypass -File ".\_packaging\build_exe.ps1"
$ErrorActionPreference = "Stop"
$Pkg   = Split-Path -Parent $MyInvocation.MyCommand.Path
$Live  = Split-Path -Parent $Pkg
$Src   = Join-Path $Pkg "build_src"
$Out   = Join-Path $Pkg "NovelPolisher_Portable"
$Work  = Join-Path $Pkg "pyi_work"
$Help  = Join-Path $Pkg "helpers"

New-Item -ItemType Directory -Force -Path $Src, $Out, $Work | Out-Null

# 1. refresh private copies of the sources (live files are only READ)
foreach ($f in "app.py","polisher.py","epub_io.py","wordcheck.py","glossary_review.py","update_check.py","lan_logs.py","audiobook.py","player.py","desktop_entry.py") { Copy-Item (Join-Path $Live $f) (Join-Path $Src $f) -Force }
if (Test-Path (Join-Path $Src "templates")) { Remove-Item (Join-Path $Src "templates") -Recurse -Force }
Copy-Item (Join-Path $Live "templates") (Join-Path $Src "templates") -Recurse -Force

# 2. build
Push-Location $Src
try {
    python -m PyInstaller --noconfirm --clean --onefile --windowed --name NovelPolisher `
        --add-data "$Src\templates;templates" --hidden-import desktop_entry --hidden-import pystray._win32 --hidden-import PIL.ImageDraw `
        --distpath "$Out" --workpath "$Work" --specpath "$Work" `
        portable_entry.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }
} finally { Pop-Location }

# 3. external prompts.json (edit/replace it later without rebuilding) + helper files
Copy-Item (Join-Path $Live "prompts.json") (Join-Path $Out "prompts.json") -Force
Copy-Item (Join-Path $Help "setup_mom_pc.bat") $Out -Force
Copy-Item (Join-Path $Help "README.txt") $Out -Force

# 4. zip
$Zip = Join-Path $Pkg "NovelPolisher_Portable.zip"
Compress-Archive -Path (Join-Path $Out "*") -DestinationPath $Zip -Force
Get-ChildItem $Out, $Zip | Select-Object Name, Length | Format-Table -AutoSize
