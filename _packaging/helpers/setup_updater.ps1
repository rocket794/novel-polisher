# setup_updater.ps1 - one-time setup of automatic updates for a portable Novel Polisher (NovelPolisher.exe).
# Copies Updater.exe next to NovelPolisher.exe, records the installed version (VERSION + _update_base\prompts.json)
# and points the Desktop shortcut "Novel Polisher" at Updater.exe. Books, progress and prompts.json are not changed.
# Usage: setup_updater.bat  [-Target <folder>] [-NoShortcut] [-NoPause]
param([string]$Target = "", [switch]$NoShortcut, [switch]$NoPause)
$ErrorActionPreference = "Stop"
$Here = $PSScriptRoot

function Done($code) { if (-not $NoPause) { Read-Host "Press Enter to close" | Out-Null }; exit $code }
function Fail($msg) { Write-Host ""; Write-Host "SETUP FAILED: $msg" -ForegroundColor Red; Write-Host "Nothing in your books or progress was changed." -ForegroundColor Yellow; Done 1 }
function IsInstall($d) { return $d -and (Test-Path -LiteralPath (Join-Path $d "NovelPolisher.exe")) }
function Norm($p) { ([IO.File]::ReadAllText($p)) -replace "\r\n", "\n" }

Write-Host "============================================================" -ForegroundColor Cyan
Write-Host "  Novel Polisher - set up automatic updates (one time)" -ForegroundColor Cyan
Write-Host "============================================================" -ForegroundColor Cyan

# ---- 1. find the Novel Polisher folder
$found = $null
if ($Target) { if (IsInstall $Target) { $found = (Resolve-Path -LiteralPath $Target).Path } else { Fail "No NovelPolisher.exe was found in: $Target" } }
if (-not $found) { $d = $Here; for ($k = 0; $k -lt 3 -and $d; $k++) { $d = Split-Path -Parent $d; if (IsInstall $d) { $found = $d; break } } }
if (-not $found) {
    try {
        $lnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Novel Polisher.lnk"
        if (Test-Path -LiteralPath $lnk) { $t = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk).TargetPath; $d = Split-Path -Parent $t; if (IsInstall $d) { $found = $d } }
    } catch {}
}
if (-not $found) { foreach ($d in "C:\NovelPolisher", "C:\Novel Polisher", "$env:USERPROFILE\NovelPolisher", "$env:USERPROFILE\Desktop\NovelPolisher_Portable", "$env:USERPROFILE\Desktop\NovelPolisher") { if (IsInstall $d) { $found = $d; break } } }
if (-not $found -and -not $NoPause) {
    Write-Host "I could not find Novel Polisher by myself. Please choose its folder (the one with NovelPolisher.exe)." -ForegroundColor Yellow
    Add-Type -AssemblyName System.Windows.Forms
    $dlg = New-Object System.Windows.Forms.FolderBrowserDialog
    $dlg.Description = "Choose the Novel Polisher folder (where NovelPolisher.exe is)"
    if ($dlg.ShowDialog() -eq "OK" -and (IsInstall $dlg.SelectedPath)) { $found = $dlg.SelectedPath }
}
if (-not $found) { Fail "Novel Polisher was not found. Run this again and choose the folder with NovelPolisher.exe." }
$T = $found
Write-Host ("Found Novel Polisher in: " + $T) -ForegroundColor Green
foreach ($n in "Updater.exe", "prompts_1.0.0.json", "prompts_1.1.0.json") { if (-not (Test-Path -LiteralPath (Join-Path $Here $n))) { Fail "$n is missing from the setup folder. Copy the whole folder again." } }

# ---- 2. which version is installed (known program files; anything else counts as 1.0.0)
$known = @{
    "DC014EE2231B5BF0F39B531CFD234F7383AE291D177EF6492DA8B3A4553C48D8" = "1.0.0"   # portable, 12 Dec 2026
    "0985919EA7A7ED611AEBB125AF146B44286927FEA0F07137436B8600C43739E6" = "1.0.0"   # with Listen tab, 14 Dec 2026
    "CC94DFC0E8E88D94310F175C0D2CCF061B045E0036599D2436708DDD0F809318" = "1.1.0"   # gender update package, Listen
    "BA3B93CFE1ADF3993EA0B0017A551066D4BD2C33DD23F47C564521D7D2A964DD" = "1.1.0"   # gender update package, plain
    "7651C693A493B05821D7EB742F9FEC3DC39D57CB349AC23F653EBDC492F3F5B5" = "1.1.0"   # release v1.1.0, Listen
    "74285AA1B3C62ED5861063B0D0B224EEF4E0D0C37AE38A17528177324CB32F24" = "1.1.0"   # release v1.1.0, plain
}
$h = (Get-FileHash -LiteralPath (Join-Path $T "NovelPolisher.exe") -Algorithm SHA256).Hash
$verFile = Join-Path $T "VERSION"
if ($known.ContainsKey($h)) { $ver = $known[$h]; $why = "recognised program file" }
elseif (Test-Path -LiteralPath $verFile) { $ver = (Get-Content -LiteralPath $verFile -TotalCount 1).Trim(); $why = "from the existing VERSION file" }
else { $ver = "1.0.0"; $why = "unknown program file - treated as 1.0.0, so the newest version will be offered" }
Write-Host "Installed version: $ver ($why)"

# ---- 3. base copy of the prompts that came with that version (lets updates keep her own prompt edits)
$baseSrc = Join-Path $Here ("prompts_" + $ver + ".json")
if (-not (Test-Path -LiteralPath $baseSrc)) { $baseSrc = Join-Path $Here "prompts_1.0.0.json" }
$pp = Join-Path $T "prompts.json"
if (Test-Path -LiteralPath $pp) {
    foreach ($v in "1.1.0", "1.0.0") { $c = Join-Path $Here ("prompts_" + $v + ".json"); if ((Norm $pp) -eq (Norm $c)) { $baseSrc = $c; Write-Host "prompts.json: unchanged copy of the $v prompts." } }
}

# ---- 4. install
try {
    $base = Join-Path $T "_update_base"
    New-Item -ItemType Directory -Force -Path $base | Out-Null
    Copy-Item -LiteralPath (Join-Path $Here "Updater.exe") -Destination (Join-Path $T "Updater.exe") -Force
    try { Unblock-File -LiteralPath (Join-Path $T "Updater.exe") } catch {}
    Copy-Item -LiteralPath $baseSrc -Destination (Join-Path $base "prompts.json") -Force
    $enc = New-Object System.Text.UTF8Encoding($false)
    [IO.File]::WriteAllText($verFile, $ver + [char]10, $enc)
    [IO.File]::WriteAllText((Join-Path $base "VERSION"), $ver + [char]10, $enc)
    Write-Host "Updater.exe, VERSION and _update_base copied." -ForegroundColor Green
} catch { Fail ("could not copy the files: " + $_.Exception.Message) }

if (-not $NoShortcut) {
    try {
        $s = (New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath("Desktop") + "\Novel Polisher.lnk")
        $s.TargetPath = (Join-Path $T "Updater.exe"); $s.WorkingDirectory = $T
        $s.IconLocation = (Join-Path $T "NovelPolisher.exe") + ",0"
        $s.Save()
        Write-Host 'Desktop shortcut "Novel Polisher" now starts Novel Polisher through the updater.' -ForegroundColor Green
    } catch { Write-Host "Could not change the Desktop shortcut. Start Updater.exe in the Novel Polisher folder instead." -ForegroundColor Yellow }
}
Write-Host ""
Write-Host "SETUP OK. From now on, open Novel Polisher with the Desktop shortcut (or Updater.exe)." -ForegroundColor Green
Write-Host "When a new version is out it asks once (Y = install), then opens Novel Polisher as usual."
Done 0
