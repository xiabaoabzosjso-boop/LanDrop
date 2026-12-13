#ifndef AppVersion
  #error Missing build version
#endif
#define ProductId "LanDrop.Desktop.93EEA8B1-8C68-49DC-B5FB-0E374F726355"
#define Running "Local\LanDrop.Desktop.Running.v1"

[Setup]
AppId={#ProductId}
AppName=LanDrop
AppVersion={#AppVersion}
AppVerName=LanDrop {#AppVersion}
AppPublisher=LanDrop
VersionInfoVersion={#AppVersion}.0
VersionInfoProductVersion={#AppVersion}.0
VersionInfoTextVersion={#AppVersion}
VersionInfoProductTextVersion={#AppVersion}
VersionInfoDescription=LanDrop Setup
DefaultDirName={localappdata}\Programs\LanDrop
DefaultGroupName=LanDrop
PrivilegesRequired=lowest
SetupArchitecture=x64
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
UsePreviousAppDir=yes
DisableWelcomePage=no
DisableDirPage=no
DisableProgramGroupPage=yes
WizardStyle=modern
SetupIconFile=..\..\landrop\assets\landrop.ico
UninstallDisplayIcon={app}\LanDrop.exe
LicenseFile=..\..\LICENSE
AppMutex={#Running}
CloseApplications=no
RestartApplications=no
OutputBaseFilename=LanDrop-{#AppVersion}-Windows-x64-Setup
Compression=lzma2
SolidCompression=yes

[Languages]
Name: "zh"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Messages]
WelcomeLabel1=欢迎安装 LanDrop
WelcomeLabel2=LanDrop {#AppVersion} 可在可信局域网中通过手机浏览器和电脑互传文件与文字。%n%n仅为当前用户安装。安装前请等待传输结束，然后在托盘菜单选择“退出 LanDrop”。%n%n同版本将修复程序文件，升级将沿用原目录。现有共享文件和设置会保留。
FinishedLabel=LanDrop 已安装。请在可信局域网内启动并扫码连接。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; Flags: unchecked
Name: "startmenu"; Description: "创建开始菜单快捷方式"

[Files]
#include PayloadList
Source: "installed.txt"; DestDir: "{app}\_internal\landrop"; Flags: ignoreversion

[Icons]
Name: "{userdesktop}\LanDrop"; Filename: "{app}\LanDrop.exe"; WorkingDir: "{app}"; Tasks: desktopicon
Name: "{userprograms}\LanDrop\LanDrop"; Filename: "{app}\LanDrop.exe"; WorkingDir: "{app}"; Tasks: startmenu

[Run]
Filename: "{app}\LanDrop.exe"; WorkingDir: "{app}"; Description: "立即启动 LanDrop"; Flags: nowait postinstall skipifsilent unchecked

[Code]
const
  UninstallKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#ProductId}_is1';

var
  PreviousDir: String;

function InitializeSetup(): Boolean;
var
  PreviousVersion: String;
  OldVersion, NewVersion: Int64;
begin
  Result := True;
  if RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', PreviousVersion) then
  begin
    RegQueryStringValue(HKCU, UninstallKey, 'InstallLocation', PreviousDir);
    Result := StrToVersion(PreviousVersion, OldVersion) and StrToVersion('{#AppVersion}', NewVersion);
    if Result then
      Result := ComparePackedVersion(OldVersion, NewVersion) <= 0;
    if not Result then
      SuppressibleMsgBox('已有较新版本或无法识别现有版本，安装已取消。', mbError, MB_OK, IDOK);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target: String;
  Entry: TFindRec;
begin
  Result := '';
  Target := AddBackslash(ExpandFileName(WizardDirValue));
  if CheckForMutexes('{#Running}') then
    Result := '请等待传输结束，从托盘退出 LanDrop 后重试。'
  else if PreviousDir <> '' then
  begin
    if CompareText(Target, AddBackslash(ExpandFileName(PreviousDir))) <> 0 then
      Result := '修复或升级时请沿用原安装目录。更换位置请先卸载。';
  end
  else if FindFirst(Target + '*', Entry) then
  begin
    try
      repeat
        if (Entry.Name <> '.') and (Entry.Name <> '..') then
        begin
          Result := '请为 LanDrop 选择一个空目录。请勿覆盖绿色版或共享目录。';
          Break;
        end;
      until not FindNext(Entry);
    finally
      FindClose(Entry);
    end;
  end;
end;
