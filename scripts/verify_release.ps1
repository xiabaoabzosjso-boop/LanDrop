[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$OutputDir,
    [switch]$Large,
    [switch]$Desktop
)
$ErrorActionPreference = 'Stop'
& "$PSScriptRoot\verify_installer.ps1" -WorkDir $WorkDir -OutputDir $OutputDir
if ($LASTEXITCODE) { throw 'Installer checks failed' }
& "$PSScriptRoot\verify_portable.ps1" -WorkDir $WorkDir -OutputDir $OutputDir -Desktop:$Desktop
if ($LASTEXITCODE) { throw 'Portable checks failed' }
$options = @()
if ($Large) { $options += '--large' }
& python -E -s -B -X utf8 "$PSScriptRoot\..\packaging\windows\verify_release.py" --work-dir $WorkDir --output-dir $OutputDir @options
exit $LASTEXITCODE
