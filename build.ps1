# Finds Python and passes everything on to build.py, for example: .\build.ps1 source
$Script = Join-Path $PSScriptRoot "build.py"
if (Get-Command "py.exe" -ErrorAction SilentlyContinue) {
    foreach ($Version in "3.13", "3.12") {
        & py.exe "-$Version" -c "" 2>$null
        if ($LASTEXITCODE -eq 0) {
            & py.exe "-$Version" $Script @args
            exit $LASTEXITCODE
        }
    }
}
if (-not (Get-Command "python.exe" -ErrorAction SilentlyContinue)) {
    Write-Host "Python was not found. Install Python 3.13 (64-bit) from https://www.python.org/"
    exit 1
}
& python.exe $Script @args
exit $LASTEXITCODE
