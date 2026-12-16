# build_gender_exes.ps1 - builds the two NovelPolisher.exe variants for the gender-timeline update (read-only on live files).
#   gender_exe_listen : from gender_src_listen (has the Listen tab), built with venv_listen like build_listen_exe.ps1
#   gender_exe_plain  : from gender_src_plain (no Listen tab), built like build_exe.ps1
$ErrorActionPreference = "Stop"
$Pkg = Split-Path -Parent $MyInvocation.MyCommand.Path
$PyL = Join-Path $Pkg "venv_listen\Scripts\python.exe"

$Src = Join-Path $Pkg "gender_src_listen"; $Out = Join-Path $Pkg "gender_exe_listen"; $Work = Join-Path $Pkg "gender_work_listen"
New-Item -ItemType Directory -Force -Path $Out, $Work | Out-Null
Push-Location $Src
try {
    & $PyL -m PyInstaller --noconfirm --clean --onefile --windowed --name NovelPolisher --add-data "$Src\templates;templates" --collect-all kokoro_onnx --collect-all espeakng_loader --collect-all phonemizer --collect-data language_tags --collect-data segments --collect-data csvw --collect-all onnxruntime --hidden-import listen --hidden-import desktop_entry --hidden-import pystray._win32 --hidden-import PIL.ImageDraw --distpath "$Out" --workpath "$Work" --specpath "$Work" portable_entry.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller (listen) failed ($LASTEXITCODE)" }
} finally { Pop-Location }

$Src = Join-Path $Pkg "gender_src_plain"; $Out = Join-Path $Pkg "gender_exe_plain"; $Work = Join-Path $Pkg "gender_work_plain"
New-Item -ItemType Directory -Force -Path $Out, $Work | Out-Null
Push-Location $Src
try {
    python -m PyInstaller --noconfirm --clean --onefile --windowed --name NovelPolisher --add-data "$Src\templates;templates" --hidden-import desktop_entry --hidden-import pystray._win32 --hidden-import PIL.ImageDraw --distpath "$Out" --workpath "$Work" --specpath "$Work" portable_entry.py
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller (plain) failed ($LASTEXITCODE)" }
} finally { Pop-Location }
Get-Item (Join-Path $Pkg "gender_exe_listen\NovelPolisher.exe"), (Join-Path $Pkg "gender_exe_plain\NovelPolisher.exe") | Select-Object FullName, Length
"BUILD DONE"
