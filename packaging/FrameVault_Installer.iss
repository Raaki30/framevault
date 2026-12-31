; Inno Setup 6 Script for FrameVault v2.0.0 Windows x64 Installer
; Least-privilege per-user installation, Desktop & Start Menu shortcuts, safe uninstallation.

[Setup]
AppId={{8D4F6A2E-1B9C-4E73-A5F2-90C8E2B41F10}
AppName=FrameVault
AppVersion=2.0.0
AppVerName=FrameVault 2.0.0
AppPublisher=FrameVault Local DAM
AppPublisherURL=https://framevault.local
DefaultDirName={localappdata}\Programs\FrameVault
DefaultGroupName=FrameVault
SetupIconFile=..\assets\framevault.ico
UninstallDisplayIcon={app}\FrameVault.exe
UninstallDisplayName=FrameVault 2.0.0
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir=..\release\windows
OutputBaseFilename=FrameVault_Setup_2.0.0_x64
Compression=lzma2/ultra64
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
DisableProgramGroupPage=yes

[Tasks]
Name: "desktopicon"; Description: "Create a &desktop shortcut"; GroupDescription: "Additional shortcuts:"; Flags: checkedonce

[Files]
Source: "..\dist\FrameVault\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\FrameVault"; Filename: "{app}\FrameVault.exe"; IconFilename: "{app}\FrameVault.exe"
Name: "{group}\Uninstall FrameVault"; Filename: "{uninstallexe}"
Name: "{userdesktop}\FrameVault"; Filename: "{app}\FrameVault.exe"; IconFilename: "{app}\FrameVault.exe"; Tasks: desktopicon

[UninstallDelete]
; Clean only disposable thumbnail/preview cache; NEVER delete user photo libraries or catalog backups
Type: filesandordirs; Name: "{localappdata}\FrameVault\cache"

[Run]
Filename: "{app}\FrameVault.exe"; Description: "Launch FrameVault now"; Flags: nowait postinstall skipifsilent
