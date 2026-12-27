$ErrorActionPreference = 'Stop'

$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$Py = Join-Path $Root '.venv\Scripts\python.exe'
if (-not (Test-Path $Py)) {
    throw "Missing virtual environment: $Py"
}

Write-Host '=== 1/2 Building PyInstaller onedir bundle ==='
if (Test-Path (Join-Path $Root 'build')) { Remove-Item -Recurse -Force (Join-Path $Root 'build') }
if (Test-Path (Join-Path $Root 'dist')) { Remove-Item -Recurse -Force (Join-Path $Root 'dist') }

& $Py -m PyInstaller --noconfirm --clean (Join-Path $Root 'MiLightTray.spec')
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller failed with exit code $LASTEXITCODE"
}

$ExePath = Join-Path $Root 'dist\MiLightTray\MiLightTray.exe'
if (-not (Test-Path $ExePath)) {
    throw "Expected output executable not found: $ExePath"
}

Write-Host "PyInstaller output ready: $ExePath"

Write-Host '=== 2/2 Compiling Inno Setup installer ==='
$Iscc = @(
    (Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source),
    'C:\Program Files (x86)\Inno Setup 6\ISCC.exe',
    'C:\Program Files\Inno Setup 6\ISCC.exe',
    "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1

if (-not $Iscc) {
    Write-Warning 'Inno Setup (ISCC.exe) not found; skipping installer build.'
    exit 0
}

& $Iscc (Join-Path $Root 'installer.iss')
if ($LASTEXITCODE -ne 0) {
    throw "ISCC failed with exit code $LASTEXITCODE"
}

Write-Host 'Build complete:'
Get-ChildItem (Join-Path $Root 'installer') -Filter '*.exe' | ForEach-Object {
    $mb = [math]::Round($_.Length / 1MB, 1)
    Write-Host "  $($_.FullName) (${mb} MB)"
}
