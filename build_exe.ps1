$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

Write-Host "Installing PyInstaller..."
py -3 -m pip install --upgrade pyinstaller
if ($LASTEXITCODE -ne 0) { throw "pip install pyinstaller failed" }

$Stage = Join-Path $Root "build-staging\mitmproxy"
$MitmSrc = "C:\Program Files\mitmproxy"
if (-not (Test-Path $MitmSrc)) { throw "mitmproxy not found at $MitmSrc" }
Write-Host "Copying mitmproxy runtime..."
New-Item -ItemType Directory -Force -Path (Split-Path $Stage) | Out-Null
if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
Copy-Item $MitmSrc $Stage -Recurse

$Dist = Join-Path $Root "release"
$Work = Join-Path $Root "build-work"
$Icon = Join-Path $Root "assets\app.ico"
$Png = Join-Path $Root "assets\app.png"
if (-not (Test-Path $Icon)) { throw "app icon not found at $Icon" }
if (-not (Test-Path $Png)) { throw "app png not found at $Png" }

# --add-data paths are resolved relative to --specpath, so use absolute paths.
$addon = Join-Path $Root "addon.py"
$defaultCfg = Join-Path $Root "config.default.json"
if (-not (Test-Path $addon)) { throw "addon.py not found at $addon" }
if (-not (Test-Path $defaultCfg)) { throw "config.default.json not found at $defaultCfg" }

Write-Host "Building OFManagerLocalAI.exe..."
$addData = @(
  "--add-data", "$addon;.",
  "--add-data", "$defaultCfg;.",
  "--add-data", "$Stage;mitmproxy",
  "--add-data", "$Icon;assets",
  "--add-data", "$Png;assets"
)
& py -3 -m PyInstaller --noconfirm --clean --onedir --windowed --name OFManagerLocalAI `
  --distpath $Dist `
  --workpath $Work `
  --specpath $Work `
  --icon $Icon `
  @addData `
  (Join-Path $Root "toggle_proxy.py")
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$exeDir = Join-Path $Dist "OFManagerLocalAI"
$exe = Join-Path $exeDir "OFManagerLocalAI.exe"
if (-not (Test-Path $exe)) { throw "Exe not created: $exe" }
$readmeTxt = Join-Path $Root "README.txt"
$readmeMd = Join-Path $Root "README.md"
if (Test-Path $readmeTxt) { Copy-Item $readmeTxt (Join-Path $exeDir "README.txt") -Force }
if (Test-Path $readmeMd) { Copy-Item $readmeMd (Join-Path $exeDir "README.md") -Force }
Write-Host "Built $exe"
Get-Item $exe | Format-List FullName, Length, LastWriteTime
