; Inno Setup script for the Windows client installer (D-04).
; Pure ASCII on purpose: avoids Windows GBK/UTF-8 BOM mojibake in Inno Setup 6.
;
; Build (called by deploy/build_release.py):
;   ISCC.exe /DAppSource="<clean staging dir>" /DOutputDir="<dist dir>" ^
;           /DOutputBaseFilename="AIWrittenTestAssist-Setup" deploy\installer.iss
;
; The source directory must already be filtered by deploy/build_release.py.
; Excludes below is defense in depth only. The resulting setup .exe can be
; Authenticode-signed afterwards via deploy\sign_client.bat.

#ifndef AppSource
  #define AppSource "..\dist\AIWrittenTestAssist"
#endif
#ifndef OutputDir
  #define OutputDir "..\dist\release"
#endif
#ifndef OutputBaseFilename
  #define OutputBaseFilename "AIWrittenTestAssist-Setup"
#endif

#define MyAppName "AI Written Test Assist"
#define MyAppVersion "1.3.0"
#define MyAppExeName "AIWrittenTestAssist.exe"

[Setup]
AppId={{8A4C2F10-6E3B-4F7A-9C5D-1B2E3F4A5C6D}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher=AI Written Test Assist
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
OutputDir={#OutputDir}
OutputBaseFilename={#OutputBaseFilename}
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
UninstallDisplayIcon={app}\{#MyAppExeName}
ChangesAssociations=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional icons:"

[Files]
; Staging folder produced by build_release.py contains client files only.
Source: "{#AppSource}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Excludes: "server.env,config.json,*.db,*.log,*.pyc,*.pfx,*.key,data\*,logs\*,tests\*,__pycache__\*"

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent
