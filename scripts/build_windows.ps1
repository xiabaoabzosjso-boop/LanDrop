[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$OutputDir,
    [string]$BuildPython = (Join-Path $WorkDir '.venv\Scripts\python.exe')
)

$ErrorActionPreference = 'Stop'
$python = $BuildPython
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Missing isolated Python: $python. Create the build venv as described in README.md."
}

$builder = Join-Path $PSScriptRoot '..\packaging\windows\build.py'
foreach ($resource in '..\landrop\assets\landrop.ico', '..\packaging\windows\desktop_launcher.py') {
    if (-not (Test-Path -LiteralPath (Join-Path $PSScriptRoot $resource) -PathType Leaf)) {
        throw "Missing desktop build resource: $resource"
    }
}
& $python -E -s -B -X utf8 $builder --work-dir $WorkDir --output-dir $OutputDir
exit $LASTEXITCODE
