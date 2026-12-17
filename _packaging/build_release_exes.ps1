# build_release_exes.ps1 - builds the GitHub release files for one version (portable exe installs):
#   NovelPolisher-listen.exe  (with the Listen tab, built with venv_listen)
#   NovelPolisher-plain.exe   (without the Listen tab)
#   Updater.exe               (updater.py from the current checkout; bundles certifi + truststore for HTTPS)
# Since 1.3.4 NovelPolisher (listen and plain) is built --windowed (no console window; tray icon by the clock).
# Updater.exe is --windowed too; with --console or when the browser cannot be opened it attaches to/opens a console.
# plus assets.json (names, sizes, SHA-256) to paste into version.json under "exe".
# Sources come from the git tag (default: v + VERSION), so the exes match exactly what source installs get.
# Usage:  powershell -ExecutionPolicy Bypass -File .\_packaging\build_release_exes.ps1 [-Tag v1.1.0] [-VenvListen <python.exe>]
param([string]$Tag = "", [string]$VenvListen = "", [string]$PlainPython = "python")
$ErrorActionPreference = "Stop"
$Pkg  = Split-Path -Parent $MyInvocation.MyCommand.Path
$Repo = Split-Path -Parent $Pkg
if (-not $Tag) { $Tag = "v" + (Get-Content (Join-Path $Repo "VERSION") -TotalCount 1).Trim() }
if (-not $VenvListen) { $VenvListen = Join-Path $Pkg "venv_listen\Scripts\python.exe" }
if (-not (Test-Path $VenvListen)) { throw "venv_listen python not found: $VenvListen (pass -VenvListen)" }
$Ver  = $Tag.TrimStart("v")
$Rel  = Join-Path $Pkg ("release_" + $Ver)
$SrcL = Join-Path $Pkg "release_src_listen"
$SrcP = Join-Path $Pkg "release_src_plain"
$SrcU = Join-Path $Pkg "release_src_updater"
foreach ($d in $Rel, $SrcL, $SrcP, $SrcU) { if (Test-Path $d) { Remove-Item $d -Recurse -Force }; New-Item -ItemType Directory -Force -Path $d | Out-Null }

# 1. sources of the tag
$tmpZip = Join-Path $Pkg ("release_src_" + $Ver + ".zip")
git -C $Repo archive --format=zip -o $tmpZip $Tag
if ($LASTEXITCODE -ne 0) { throw "git archive $Tag failed" }
Expand-Archive -Path $tmpZip -DestinationPath $SrcL -Force
Remove-Item $tmpZip
Copy-Item (Join-Path $SrcL "_packaging\build_src\portable_entry.py") $SrcL -Force
# 1.3.7: every <script> in templates\index.html must be closed properly and pass node --check (1.3.6 shipped a broken closing tag)
$CheckPy = if (Test-Path $VenvListen) { $VenvListen } else { $PlainPython }
& $CheckPy (Join-Path $Repo "_packaging\check_html_scripts.py") (Join-Path $SrcL "templates\index.html") | Out-Host
if ($LASTEXITCODE -ne 0) { throw "script check failed for templates\index.html" }

# 2. plain variant = the same sources without the Listen tab
Copy-Item (Join-Path $SrcL "*") $SrcP -Recurse -Force
Remove-Item (Join-Path $SrcP "listen.py"), (Join-Path $SrcP "templates\listen_tab.js"), (Join-Path $SrcP "templates\listen_tab.css") -Force
function Strip($path, $patterns) {
    $lines = [IO.File]::ReadAllLines($path)
    $keep = $lines | Where-Object { $l = $_.Trim(); -not ($patterns | Where-Object { $l -like $_ }) }
    $removed = $lines.Count - @($keep).Count
    if ($removed -ne $patterns.Count) { throw "plain variant: expected to remove $($patterns.Count) lines from $path, removed $removed" }
    [IO.File]::WriteAllLines($path, [string[]]$keep, (New-Object System.Text.UTF8Encoding($false)))
}
Strip (Join-Path $SrcP "app.py") @("import listen", "listen.register(app)*")
Strip (Join-Path $SrcP "templates\index.html") @('*/listen/static/listen_tab.css*', '*data-tab="listen-page"*', '<div id="listen-page"*', '*/listen/static/listen_tab.js*')

# 3. build
function Build($py, $src, $name, $extra, $window = "--windowed") {
    $out = Join-Path $src "dist"; $work = Join-Path $src "work"
    Push-Location $src
    try {
        & $py -m PyInstaller --noconfirm --clean --onefile $window --name $name --distpath $out --workpath $work --specpath $work @extra | Out-Host
        if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed for $name ($LASTEXITCODE)" }
    } finally { Pop-Location }
    return (Join-Path $out ($name + ".exe"))
}
$l = Build $VenvListen $SrcL "NovelPolisher" @("--add-data", "$SrcL\templates;templates", "--collect-all", "kokoro_onnx", "--collect-all", "espeakng_loader", "--collect-all", "phonemizer", "--collect-data", "language_tags", "--collect-data", "segments", "--collect-data", "csvw", "--collect-all", "onnxruntime", "--hidden-import", "listen", "--hidden-import", "desktop_entry", "--hidden-import", "lan_logs", "--hidden-import", "audiobook", "--hidden-import", "player", "--hidden-import", "pystray._win32", "--hidden-import", "PIL.Image", "--hidden-import", "PIL.ImageDraw", "portable_entry.py")
Copy-Item $l (Join-Path $Rel "NovelPolisher-listen.exe")
$p = Build $PlainPython $SrcP "NovelPolisher" @("--add-data", "$SrcP\templates;templates", "--hidden-import", "desktop_entry", "--hidden-import", "lan_logs", "--hidden-import", "audiobook", "--hidden-import", "player", "--hidden-import", "pystray._win32", "--hidden-import", "PIL.Image", "--hidden-import", "PIL.ImageDraw", "portable_entry.py")
Copy-Item $p (Join-Path $Rel "NovelPolisher-plain.exe")
Copy-Item (Join-Path $Repo "updater.py") $SrcU
$u = Build $PlainPython $SrcU "Updater" @("--hidden-import", "certifi", "--collect-data", "certifi", "--hidden-import", "truststore", "updater.py")
Copy-Item $u (Join-Path $Rel "Updater.exe")

# 4. assets.json
function Info($f) { $i = Get-Item $f; [ordered]@{ name = $i.Name; size = $i.Length; sha256 = (Get-FileHash $f -Algorithm SHA256).Hash.ToLower() } }
$assets = [ordered]@{
    assets  = [ordered]@{ listen = (Info (Join-Path $Rel "NovelPolisher-listen.exe")); plain = (Info (Join-Path $Rel "NovelPolisher-plain.exe")) }
    updater = (Info (Join-Path $Rel "Updater.exe"))
}
$assets | ConvertTo-Json -Depth 5 | Set-Content (Join-Path $Rel "assets.json") -Encoding UTF8
Get-ChildItem $Rel | Select-Object Name, Length | Format-Table -AutoSize
"BUILD DONE: $Rel"
