#Requires -Version 5.1
<#
.SYNOPSIS
    Compiles sitemap-tracker into a standalone Windows binary with Nuitka.

.DESCRIPTION
    Self-contained --standalone build (no Python install needed on the target).
    Bundles the Playwright Node driver and a copy of the Chromium browser into
    dist\sitemap-tracker\browsers\, so render mode works without a separate
    Playwright install on the target machine. __main__.py points
    PLAYWRIGHT_BROWSERS_PATH at that folder when running as a compiled binary.

    Output: dist\sitemap-tracker\sitemap-tracker.exe plus its DLLs and
    browsers\, and dist\sitemap-tracker-vX.Y.Z-windows-x64.zip to hand out.
#>

$ErrorActionPreference = "Stop"

$root    = $PSScriptRoot
$entry   = Join-Path $root "src\sitemap_tracker\__main__.py"
$initPy  = Join-Path $root "src\sitemap_tracker\__init__.py"
$outDir  = Join-Path $root "dist"
$distDir = Join-Path $outDir "sitemap-tracker"

# venv mit dem Lockfile abgleichen - VOR der python-Ermittlung, damit .venv
# auch bei einem frischen Checkout (z.B. CI) existiert. --inexact laesst das
# ad-hoc installierte nuitka unangetastet.
if (Get-Command uv -ErrorAction SilentlyContinue) {
    Write-Host "Syncing venv (uv sync --inexact)..." -ForegroundColor Cyan
    & uv sync --inexact --project $root
    if ($LASTEXITCODE -ne 0) { throw "uv sync fehlgeschlagen" }
}

$venvPython = Join-Path $root ".venv\Scripts\python.exe"
$python = if (Test-Path $venvPython) { $venvPython } else { "python" }

# Chromium pruefen/aktualisieren - 'playwright install' ist idempotent und
# laedt nur, wenn die erwartete Version fehlt oder veraltet ist.
Write-Host "Checking Playwright Chromium..." -ForegroundColor Cyan
& $python -m playwright install chromium
if ($LASTEXITCODE -ne 0) { throw "playwright install fehlgeschlagen" }

$version = ([regex]'__version__\s*=\s*"([^"]+)"').Match((Get-Content -Raw $initPy)).Groups[1].Value
if (-not $version) { throw "Konnte __version__ nicht aus $initPy lesen" }

Write-Host "Compiling sitemap-tracker v$version with Nuitka..." -ForegroundColor Cyan
if (Test-Path $distDir) { Remove-Item -Recurse -Force $distDir }
$started = Get-Date

# --include-package-data=sitemap_tracker : app.tcss + locale\*.json
# Den Playwright-Node-Treiber NICHT explizit einschliessen - das macht Nuitkas
# eingebautes playwright-Plugin. Ein zusaetzliches --include-package-data=
# playwright kollidiert unter Linux mit dem Plugin ("data file
# 'playwright/driver/node' conflicts with exe").
$nuitkaArgs = @(
    "--standalone"
    "--assume-yes-for-downloads"
    "--remove-output"
    "--include-package=sitemap_tracker"
    "--include-package-data=sitemap_tracker"
    "--output-dir=$outDir"
    "--output-filename=sitemap-tracker.exe"
    "--company-name=Michael Blaess"
    "--product-name=sitemap-tracker"
    "--file-version=$version"
    "--product-version=$version"
)

# App-Icon in die EXE einbetten (assets\icon.ico, multi-resolution).
$iconPath = Join-Path $root "assets\icon.ico"
if (Test-Path $iconPath) {
    $nuitkaArgs += "--windows-icon-from-ico=$iconPath"
} else {
    Write-Host "Hinweis: $iconPath fehlt - EXE wird ohne Icon gebaut." -ForegroundColor Yellow
}

# Nuitka als Build-Tool sicherstellen (kein Dev-Dep, wird ad-hoc installiert).
# 'uv sync' ohne --inexact entfernt es wieder, daher: nach jedem Sync pruefen.
& $python -m nuitka --version 2>$null 1>$null
if ($LASTEXITCODE -ne 0) {
    Write-Host "Nuitka fehlt im venv - installiere..." -ForegroundColor Yellow
    & uv pip install nuitka
    if ($LASTEXITCODE -ne 0) { throw "Nuitka-Installation fehlgeschlagen" }
}

& $python -m nuitka @nuitkaArgs $entry

if ($LASTEXITCODE -ne 0) { throw "Nuitka-Build fehlgeschlagen (Exit $LASTEXITCODE)" }

# Nuitka benennt den dist-Ordner nach dem Hauptmodul (__main__.dist) - umbenennen
$nuitkaDist = Join-Path $outDir "__main__.dist"
if (Test-Path $nuitkaDist) { Rename-Item -Path $nuitkaDist -NewName "sitemap-tracker" }

# Chromium aus dem Playwright-Cache in dist\...\browsers\ kopieren, damit der
# Render-Modus ohne separate Playwright-Installation laeuft. __main__.py setzt
# PLAYWRIGHT_BROWSERS_PATH auf diesen Ordner (Nuitka-Erkennung via __compiled__).
Write-Host "Bundling Chromium headless shell..." -ForegroundColor Cyan
$browsersDir = Join-Path $distDir "browsers"
New-Item -ItemType Directory -Path $browsersDir -Force | Out-Null
$cache = Join-Path $env:LOCALAPPDATA "ms-playwright"
# Nur die NEUESTE Headless-Shell kopieren (~265 MB). Alle Use-Cases laufen
# headless (Azure-Pipeline + Standalone-Terminal-TUI) - das volle Chromium
# (~407 MB) wird nie gebraucht. --no-headless faellt auf System-Chrome
# zurueck (channel="chrome"). Der Cache kann veraltete Versionen enthalten,
# daher gezielt die hoechste Versionsnummer.
$latest = Get-ChildItem -Path $cache -Directory -Filter "chromium_headless_shell-*" |
    Sort-Object { [int]($_.Name -replace '.*-', '') } -Descending |
    Select-Object -First 1
if (-not $latest) { throw "Kein chromium_headless_shell im Playwright-Cache gefunden" }
Copy-Item -Recurse -Force $latest.FullName (Join-Path $browsersDir $latest.Name)

# Selbsttest gegen die FERTIGE Binary: ein gruener Compile beweist nicht, dass
# das Programm startet.
$exe = Join-Path $distDir "sitemap-tracker.exe"
Write-Host "Selbsttest..." -ForegroundColor Cyan
$ErrorActionPreference = "Continue"
$ausgabe = (& $exe --help 2>&1 | Out-String).Trim()
$code = $LASTEXITCODE
$ErrorActionPreference = "Stop"
if ($code -ne 0) { throw "Selbsttest fehlgeschlagen (Exit $code): $ausgabe" }
if ($ausgabe -notmatch [regex]::Escape($version)) {
    throw "Selbsttest nennt Version $version nicht: $ausgabe"
}

$elapsed = [int]((Get-Date) - $started).TotalSeconds
$sizeMB  = [math]::Round(((Get-ChildItem -Recurse $distDir | Measure-Object Length -Sum).Sum) / 1MB, 1)

# Verteilbares ZIP - "windows" im Namen, damit install.ps1 das Asset findet
$zip = Join-Path $outDir "sitemap-tracker-v$version-windows-x64.zip"
if (Test-Path $zip) { Remove-Item -Force $zip }
Compress-Archive -Path $distDir -DestinationPath $zip
$zipMB = [math]::Round((Get-Item $zip).Length / 1MB, 1)

Write-Host ""
Write-Host "Done in ${elapsed}s" -ForegroundColor Green
Write-Host "  dist folder : $distDir  (${sizeMB} MB)"
Write-Host "  zip         : $zip  (${zipMB} MB)"
Write-Host "  run         : $exe"
