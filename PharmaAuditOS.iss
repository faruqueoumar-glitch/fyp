#define AppName "PharmaAudit OS"
#define AppExeName "PharmaAuditOS.exe"
#define AppPublisher "PharmaAudit OS"
#define AppVersion "1.0.0"

[Setup]
AppId={{A5A6BB4E-9E4A-4D5C-8C9A-0D0F2E1C7B33}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher={#AppPublisher}
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
UninstallDisplayName={#AppName}
OutputDir=dist
OutputBaseFilename=PharmaAuditOS_Setup
SetupIconFile=build_assets\app_icon.ico
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
Compression=lzma
SolidCompression=yes
DisableDirPage=no

[Files]
Source: "dist\PharmaAuditOS\*"; DestDir: "{app}"; Flags: recursesubdirs createallsubdirs ignoreversion

[Icons]
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autoprograms}\{#AppName}\{#AppName}"; Filename: "{app}\{#AppExeName}"; WorkingDir: "{app}"
Name: "{autoprograms}\{#AppName}\Uninstall {#AppName}"; Filename: "{uninstallexe}"

[Run]
Filename: "{app}\{#AppExeName}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent

