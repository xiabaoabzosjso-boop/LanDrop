[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$OutputDir,
    [switch]$Desktop
)

$ErrorActionPreference = 'Stop'
$verifier = Join-Path $PSScriptRoot '..\packaging\windows\verify.py'
$options = @()
if ($Desktop) { $options += '--desktop' }
& python -E -s -B -X utf8 $verifier --work-dir $WorkDir --output-dir $OutputDir @options
exit $LASTEXITCODE
