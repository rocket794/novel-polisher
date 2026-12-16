# build_listen_exe.ps1 - builds NovelPolisher.exe (with the Listen tab) from _packaging\listen_src using venv_listen (Python 3.14).
$ErrorActionPreference = "Stop"
$Pkg  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Src  = Join-Path $Pkg "listen_src"
$Out  = Join-Path $Pkg "listen_exe"
$Work = Join-Path $Pkg "pyi_work_listen"
$Py   = Join-Path $Pkg "venv_listen\Scripts\python.exe"
New-Item -ItemType Directory -Force -Path $Out, $Work | Out-Null
Push-Location $Src
try {
    & $Py -m PyInstaller --noconfirm --clean --onefile --windowed --name NovelPolisher `
        --add-data "$Src\templates;templates" `
        --collect-all kokoro_onnx --collect-all espeakng_loader --collect-all phonemizer `
        --collect-data language_tags --collect-data segments --collect-data csvw --collect-all onnxruntime `
        --hidden-import listen --hidden-import desktop_entry --hidden-import pystray._win32 --hidden-import PIL.ImageDraw `
        --distpath "$Out" --workpath "$Work" --specpath "$Work" `
        portable_entry.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed ($LASTEXITCODE)" }
} finally { Pop-Location }
Get-Item (Join-Path $Out "NovelPolisher.exe") | Select-Object Name, Length
