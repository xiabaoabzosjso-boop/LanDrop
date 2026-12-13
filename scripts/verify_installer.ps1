[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$WorkDir,
    [Parameter(Mandatory)][string]$OutputDir,
    [switch]$IsolatedInstallTest
)

$ErrorActionPreference = 'Stop'
$tool = Join-Path $PSScriptRoot '..\packaging\windows\release.py'
& python -E -s -B -X utf8 $tool verify --work-dir $WorkDir --output-dir $OutputDir
if ($LASTEXITCODE) { throw 'Release checksum or ZIP verification failed' }
$versionLine = Get-Content -LiteralPath "$PSScriptRoot\..\landrop\__init__.py" -Encoding UTF8 | Select-String '^__version__'
$version = [regex]::Match($versionLine, '\d+\.\d+\.\d+').Value
$setup = Join-Path $OutputDir "LanDrop-$version-Windows-x64-Setup.exe"
$expected = @(
    @($setup, 'LanDrop Setup'),
    @("$OutputDir\LanDrop-Portable\LanDrop.exe", 'LanDrop Desktop'),
    @("$OutputDir\LanDrop-Portable\LanDrop-CLI.exe", 'LanDrop-CLI Console')
)
foreach ($entry in $expected) {
    $meta = (Get-Item -LiteralPath $entry[0]).VersionInfo
    if ($meta.FileVersion.Trim() -ne $version -or $meta.ProductVersion.Trim() -ne $version -or $meta.FileDescription.Trim() -ne $entry[1]) {
        throw "Version mismatch: $($meta.FileDescription), $($meta.FileVersion), $($meta.ProductVersion)"
    }
    Write-Output "$($meta.FileDescription.Trim()) $($meta.FileVersion.Trim()) / $($meta.ProductVersion.Trim())"
}
if (-not $IsolatedInstallTest) {
    Write-Output 'Static installer checks only. Install and uninstall were NOT run.'
    return
}

$key = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\LanDrop.Desktop.93EEA8B1-8C68-49DC-B5FB-0E374F726355_is1'
$desktopLink = Join-Path ([Environment]::GetFolderPath('DesktopDirectory')) 'LanDrop.lnk'
$menuLink = Join-Path ([Environment]::GetFolderPath('Programs')) 'LanDrop\LanDrop.lnk'
if ((Test-Path -LiteralPath $key) -or (Test-Path -LiteralPath $desktopLink) -or
    (Test-Path -LiteralPath $menuLink) -or (Get-Process -Name LanDrop -ErrorAction SilentlyContinue)) {
    throw 'Use a clean, explicitly authorized disposable Windows test account.'
}
$lab = Join-Path $WorkDir ("install-test-" + [guid]::NewGuid().ToString('N'))
$app = Join-Path $lab '中文 安装目录'
$shared = Join-Path $lab 'shared'
$config = Join-Path $lab 'config\settings.json'
New-Item -ItemType Directory -Path $shared,(Split-Path -Parent $config) | Out-Null
$settings = @{shared_dir=$shared; minimize_to_tray=$false; preferred_port=0}
[IO.File]::WriteAllText($config, ($settings | ConvertTo-Json), [Text.UTF8Encoding]::new($false))
$original = (Get-FileHash -LiteralPath $config).Hash
$sentinel = Join-Path $shared 'sample.txt'
Set-Content -LiteralPath $sentinel -Value 'shared' -Encoding UTF8
foreach ($cycle in 1,2) {
    foreach ($attempt in 1,2) {
        $result = Start-Process -FilePath $setup -WindowStyle Hidden -Wait -PassThru -ArgumentList @(
            '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART','/TASKS=desktopicon,startmenu',('/DIR="' + $app + '"'))
        if ($result.ExitCode -or (Get-ItemProperty -LiteralPath $key).DisplayVersion -ne $version) { throw 'Install failed' }
    }
    $exe = Join-Path $app 'LanDrop.exe'
    if ((Get-FileHash -LiteralPath $exe).Hash -ne (Get-FileHash -LiteralPath $expected[1][0]).Hash) { throw 'Wrong EXE' }
    $shell = New-Object -ComObject WScript.Shell
    foreach ($link in $desktopLink,$menuLink) {
        if (-not (Test-Path -LiteralPath $link) -or $shell.CreateShortcut($link).TargetPath -ne $exe) {
            throw 'Invalid shortcut'
        }
    }
    $extra = Join-Path $app 'keep.txt'
    Set-Content -LiteralPath $extra -Value 'extra' -Encoding UTF8
    $uninstall = Join-Path $app 'unins000.exe'
    $result = Start-Process -FilePath $uninstall -WindowStyle Hidden -Wait -PassThru -ArgumentList '/VERYSILENT /SUPPRESSMSGBOXES /NORESTART'
    if ($result.ExitCode) { throw 'Uninstall failed' }
    foreach ($path in $exe,$desktopLink,$menuLink,$key,$uninstall) {
        if (Test-Path -LiteralPath $path) { throw "Unexpected installation remnant: $path" }
    }
    if ((Get-Content -LiteralPath $extra) -ne 'extra' -or (Get-Content -LiteralPath $sentinel) -ne 'shared' -or
        (Get-FileHash -LiteralPath $config).Hash -ne $original) { throw 'Data was changed' }
    if ($cycle -eq 1) { $app = Join-Path $lab '中文 重新安装' }
}
Write-Output "Install, repair, removal and reinstall completed in $lab"
