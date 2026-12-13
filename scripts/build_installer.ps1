[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$OutputDir,
    [Parameter(Mandatory)][string]$ISCC,
    [string]$BuildPython = (Join-Path $WorkDir '.venv\Scripts\python.exe'),
    [switch]$Desktop
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$release = Join-Path $root 'packaging\windows\release.py'
$options = @('--work-dir', $WorkDir, '--output-dir', $OutputDir, '--iscc', $ISCC)
$log = Join-Path $WorkDir ("release-" + [guid]::NewGuid().ToString('N') + '.log')
Start-Transcript -Path $log -NoClobber
Push-Location $root
try {
    & $BuildPython -E -s -B -X utf8 $release check @options
    if ($LASTEXITCODE) { throw 'Environment verification failed' }
    & $BuildPython -E -s -B -X utf8 -m unittest discover -s tests -v
    if ($LASTEXITCODE) { throw 'Unit tests failed' }
    & "$PSScriptRoot\build_windows.ps1" -WorkDir $WorkDir -OutputDir $OutputDir -BuildPython $BuildPython
    if ($LASTEXITCODE) { throw 'Portable build failed' }
    & "$PSScriptRoot\verify_portable.ps1" -WorkDir $WorkDir -OutputDir $OutputDir -Desktop:$Desktop
    if ($LASTEXITCODE) { throw 'Portable verification failed' }
    & $BuildPython -E -s -B -X utf8 $release compile @options
    if ($LASTEXITCODE) { throw 'Installer build failed' }
    & "$PSScriptRoot\verify_installer.ps1" -WorkDir $WorkDir -OutputDir $OutputDir
    if ($LASTEXITCODE) { throw 'Installer verification failed' }
} finally {
    Pop-Location
    Stop-Transcript
}
