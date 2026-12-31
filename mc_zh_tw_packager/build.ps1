param(
    [ValidateSet("gui", "cli")]
    [string]$Mode = "gui"
)

$ErrorActionPreference = "Stop"
$projectRoot = $PSScriptRoot
$name = if ($Mode -eq "gui") { "MCZhTwPackager" } else { "MCZhTwPackagerCLI" }
$workPath = Join-Path $projectRoot "build\$Mode"
$distPath = Join-Path $projectRoot "dist"
$applicationPath = Join-Path $distPath $name

Push-Location $projectRoot
try {
    $pyinstallerArgs = @(
        "--noconfirm",
        "--clean",
        "--onedir",
        "--name", $name,
        "--distpath", $distPath,
        "--workpath", $workPath,
        "--specpath", $workPath,
        "--collect-all", "opencc"
    )
    if ($Mode -eq "gui") {
        $pyinstallerArgs += "--windowed"
    }
    $pyinstallerArgs += ".\src\main.py"

    & python -m PyInstaller @pyinstallerArgs
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller failed with exit code $LASTEXITCODE."
    }

    Copy-Item -Path (Join-Path $projectRoot "config") -Destination $applicationPath -Recurse -Force
    Write-Host "Build complete: $applicationPath"
}
finally {
    Pop-Location
}
