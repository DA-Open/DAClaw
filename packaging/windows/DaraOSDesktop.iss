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

[Setup]
AppId={{3C9E19F3-2FFA-42EC-8BBC-04EE4A78A795}
AppName=DaraOS Desktop
AppVersion={#ProductVersion}
AppPublisher=DA-Open
DefaultDirName={localappdata}\Programs\DaraOS Desktop
DefaultGroupName=DaraOS Desktop
DisableProgramGroupPage=yes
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

[Tasks]
Name: desktopicon; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
Source: "{#Payload}\*"; DestDir: "{#VersionDirectory}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\DaraOS Desktop"; Filename: "{#VersionDirectory}\shell\DaraOS.exe"; WorkingDir: "{#VersionDirectory}"; IconFilename: "{#VersionDirectory}\DaraOS.ico"; AppUserModelID: "org.daopen.daraos.desktop"
Name: "{autodesktop}\DaraOS Desktop"; Filename: "{#VersionDirectory}\shell\DaraOS.exe"; WorkingDir: "{#VersionDirectory}"; IconFilename: "{#VersionDirectory}\DaraOS.ico"; Tasks: desktopicon

[Run]
Filename: "{#VersionDirectory}\shell\DaraOS.exe"; Description: "{cm:LaunchProgram,DaraOS Desktop}"; Flags: nowait postinstall skipifsilent unchecked
