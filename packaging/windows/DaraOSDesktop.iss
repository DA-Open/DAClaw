#ifndef Payload
  #error Define Payload with the verified desktop staging directory.
#endif
#ifndef Destination
  #error Define Destination with the installer output directory.
#endif
#ifndef ProductVersion
  #error Define ProductVersion with the x.y.z release version.
#endif
#ifndef ShortCommit
  #error Define ShortCommit with the source commit.
#endif
#define VersionDirectory "{app}\versions\" + ProductVersion + "-" + ShortCommit
#define ProductId "{3C9E19F3-2FFA-42EC-8BBC-04EE4A78A795}"

[Setup]
AppId={{#ProductId}
AppName=DaraOS Desktop
AppVersion={#ProductVersion}
AppPublisher=DA-Open
DefaultDirName={localappdata}\Programs\DaraOS Desktop
DefaultGroupName=DaraOS Desktop
DisableProgramGroupPage=yes
; Inno restores a previous /NOICONS choice only when this is enabled.
AllowNoIcons=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
SetupIconFile={#Payload}\DaraOS.ico
UninstallDisplayIcon={#VersionDirectory}\DaraOS.ico
UninstallDisplayName=DaraOS Desktop
OutputDir={#Destination}
OutputBaseFilename=DaraOS-Setup
VersionInfoVersion={#ProductVersion}.0
Compression=lzma2/normal
SolidCompression=yes
WizardStyle=modern
CloseApplications=no
RestartApplications=no

[Languages]
Name: english; MessagesFile: compiler:Default.isl
Name: chinesesimplified; MessagesFile: compiler:Languages\ChineseSimplified.isl

[CustomMessages]
english.CloseDaraOS=Exit DaraOS Desktop and wait for its local services to stop, then try again.
chinesesimplified.CloseDaraOS=请先退出 DaraOS Desktop，等待本机服务停止，再重试。

[Tasks]
Name: desktopicon; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Payload}\*"; DestDir: "{#VersionDirectory}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\DaraOS Desktop"; Filename: "{#VersionDirectory}\shell\DaraOS.exe"; WorkingDir: "{#VersionDirectory}"; IconFilename: "{#VersionDirectory}\DaraOS.ico"; AppUserModelID: "org.daopen.daraos.desktop"
Name: "{autodesktop}\DaraOS Desktop"; Filename: "{#VersionDirectory}\shell\DaraOS.exe"; WorkingDir: "{#VersionDirectory}"; IconFilename: "{#VersionDirectory}\DaraOS.ico"; Tasks: desktopicon

[Run]
Filename: "{#VersionDirectory}\shell\DaraOS.exe"; Description: "{cm:LaunchProgram,DaraOS Desktop}"; Flags: nowait postinstall skipifsilent unchecked

[Code]
function OpenExistingImage(const Name: string; Access, Share: DWORD; Security: THandle;
  Disposition, Flags: DWORD; Template: THandle): THandle;
  external 'CreateFileW@kernel32.dll stdcall';
function CloseImage(Handle: THandle): BOOL;
  external 'CloseHandle@kernel32.dll stdcall';

function ImageInUse(const Name: string): Boolean;
var
  Handle: THandle;
  LastError: Integer;
begin
  { OPEN_EXISTING with write access tests the image lock without changing bytes. }
  Handle := OpenExistingImage(Name, $40000000, 7, 0, 3, $00200080, 0);
  Result := False;
  if Handle <> THandle(-1) then
    CloseImage(Handle)
  else
  begin
    LastError := DLLGetLastError;
    Result := (LastError = 32) or (LastError = 33) or (LastError = 1224);
  end;
end;

function DesktopInUse(const InstallDir: string): Boolean;
var
  Versions, Layout: string;
  Entry: TFindRec;
begin
  Result := False;
  if InstallDir = '' then Exit;
  Versions := AddBackslash(InstallDir) + 'versions\';
  if not FindFirst(Versions + '*-*', Entry) then Exit;
  try
    repeat
      if (Entry.Attributes and $410) = $10 then
      begin
        Layout := Versions + Entry.Name + '\';
        Result := ImageInUse(Layout + 'shell\DaraOS.exe') or
          ImageInUse(Layout + 'runtime\python\python.exe') or
          ImageInUse(Layout + 'runtime\postgresql\bin\postgres.exe');
      end;
      if Result then Exit;
    until not FindNext(Entry);
  finally
    FindClose(Entry);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): string;
var
  PreviousInstall: string;
begin
  Result := '';
  RegQueryStringValue(HKCU,
    'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#ProductId}_is1',
    'InstallLocation', PreviousInstall);
  if DesktopInUse(ExpandConstant('{app}')) or DesktopInUse(PreviousInstall) then
  begin
    Log('DaraOS Desktop or its bundled services are still running.');
    Result := CustomMessage('CloseDaraOS');
  end;
end;

function InitializeUninstall: Boolean;
begin
  Result := not DesktopInUse(ExpandConstant('{app}'));
  if not Result then
  begin
    Log('DaraOS Desktop or its bundled services are still running.');
    SuppressibleMsgBox(CustomMessage('CloseDaraOS'), mbError, MB_OK, IDOK);
  end;
end;
