$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

function Invoke-Python {
    param([Parameter(Mandatory = $true)][string[]]$PythonArgs)
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 @PythonArgs
    } elseif (Get-Command python -ErrorAction SilentlyContinue) {
        & python @PythonArgs
    } else {
        throw "Python 3 was not found. Install Python 3.12+ or the Windows py launcher."
    }
    if ($LASTEXITCODE -ne 0) {
        throw "Python command failed: $($PythonArgs -join ' ')"
    }
}

function Get-MitmproxySource {
    $official = Join-Path $env:ProgramFiles "mitmproxy"
    if (-not $official) { $official = "C:\Program Files\mitmproxy" }
    if (Test-Path (Join-Path $official "bin\mitmdump.exe")) {
        Write-Host "Using installed mitmproxy at $official"
        return $official
    }

    if ($env:MITMPROXY_HOME) {
        $custom = $env:MITMPROXY_HOME
        if (Test-Path (Join-Path $custom "bin\mitmdump.exe")) {
            Write-Host "Using mitmproxy at $custom"
            return $custom
        }
    }

    $version = if ($env:MITMPROXY_VERSION) { $env:MITMPROXY_VERSION.Trim() } else { "12.3.1" }
    $cache = Join-Path $Root "build-staging\mitmproxy-download"
    $zip = Join-Path $cache "mitmproxy-$version-windows-x86_64.zip"
    $extract = Join-Path $cache "extracted"
    $normalized = Join-Path $cache "runtime"
    $url = "https://downloads.mitmproxy.org/$version/mitmproxy-$version-windows-x86_64.zip"

    New-Item -ItemType Directory -Force -Path $cache | Out-Null
    if (-not (Test-Path $zip)) {
        Write-Host "Downloading official mitmproxy $version Windows build..."
        & curl.exe -L --fail --retry 3 -o $zip $url
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path $zip)) {
            throw "Failed to download mitmproxy from $url"
        }
    } else {
        Write-Host "Using cached mitmproxy zip: $zip"
    }

    if (Test-Path $extract) { Remove-Item $extract -Recurse -Force }
    Expand-Archive -LiteralPath $zip -DestinationPath $extract -Force

    $exe = Get-ChildItem -Path $extract -Recurse -Filter "mitmdump.exe" | Select-Object -First 1
    if (-not $exe) {
        throw "mitmdump.exe was not found in the official mitmproxy zip"
    }

    if ($exe.Directory.Name -eq "bin") {
        return $exe.Directory.Parent.FullName
    }

    if (Test-Path $normalized) { Remove-Item $normalized -Recurse -Force }
    $bin = Join-Path $normalized "bin"
    New-Item -ItemType Directory -Force -Path $bin | Out-Null
    Copy-Item -Path (Join-Path $exe.Directory.FullName "*") -Destination $bin -Recurse -Force
    if (-not (Test-Path (Join-Path $bin "mitmdump.exe"))) {
        throw "Failed to stage mitmdump.exe from the official mitmproxy zip"
    }
    return $normalized
}

Write-Host "Installing PyInstaller..."
Invoke-Python -PythonArgs @("-m", "pip", "install", "--upgrade", "pyinstaller")

$Stage = Join-Path $Root "build-staging\mitmproxy"
$MitmSrc = Get-MitmproxySource
Write-Host "Copying mitmproxy runtime..."
New-Item -ItemType Directory -Force -Path (Split-Path $Stage) | Out-Null
if (Test-Path $Stage) { Remove-Item $Stage -Recurse -Force }
Copy-Item $MitmSrc $Stage -Recurse
if (-not (Test-Path (Join-Path $Stage "bin\mitmdump.exe"))) {
    throw "mitmdump.exe missing after staging mitmproxy from $MitmSrc"
}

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
Invoke-Python -PythonArgs (@(
    "-m", "PyInstaller", "--noconfirm", "--clean", "--onedir", "--windowed",
    "--name", "OFManagerLocalAI",
    "--distpath", $Dist,
    "--workpath", $Work,
    "--specpath", $Work,
    "--icon", $Icon
) + $addData + @((Join-Path $Root "toggle_proxy.py")))

$exeDir = Join-Path $Dist "OFManagerLocalAI"
$exe = Join-Path $exeDir "OFManagerLocalAI.exe"
if (-not (Test-Path $exe)) { throw "Exe not created: $exe" }
$readmeTxt = Join-Path $Root "README.txt"
$readmeMd = Join-Path $Root "README.md"
if (Test-Path $readmeTxt) { Copy-Item $readmeTxt (Join-Path $exeDir "README.txt") -Force }
if (Test-Path $readmeMd) { Copy-Item $readmeMd (Join-Path $exeDir "README.md") -Force }
Write-Host "Built $exe"
Get-Item $exe | Format-List FullName, Length, LastWriteTime
