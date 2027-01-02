; WipoGram Desktop — single-file Windows x64 installer.
; The user downloads one setup EXE. The installer places the app and required
; runtime components in Program Files (per-user LocalAppData), then creates
; one normal desktop shortcut. User data is deliberately not deleted on uninstall.

#define MyAppId "AFB5AC1D-1C1D-4D49-9B2D-84D5CB147563"
#define MyAppName "WipoGram"
#define MyAppPublisher "WipoGram"
#define MyAppVersion GetEnv("WIPO_APP_VERSION")
#define PayloadPath GetEnv("WIPO_PAYLOAD_PATH")
#define SourcePath GetEnv("WIPO_SOURCE_PATH")
#define OutputPath GetEnv("WIPO_OUTPUT_PATH")
#define CurrentYear GetDateTimeString('yyyy','','')

[Setup]
AppId={{{#MyAppId}}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion} (64-bit)
AppPublisher={#MyAppPublisher}
AppCopyright=Copyright (C) {#CurrentYear} {#MyAppPublisher}
VersionInfoCompany={#MyAppPublisher}
VersionInfoDescription={#MyAppName} Desktop
VersionInfoProductName={#MyAppName}
VersionInfoProductVersion={#MyAppVersion}
DefaultDirName={localappdata}\Programs\WipoGram
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
DisableWelcomePage=no
OutputDir={#OutputPath}
OutputBaseFilename=WipoGram-Setup-win64
SetupIconFile={#SourcePath}\Resources\art\icon256.ico
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\WipoGram.exe
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
Compression=lzma2/ultra64
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes
RestartApplications=no
SetupLogging=yes
Uninstallable=yes
VersionInfoVersion={#MyAppVersion}.0

[Languages]
Name: "russian"; MessagesFile: "compiler:Languages\Russian.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
; Payload is pre-staged by the build workflow and contains only the EXE,
; runtime DLLs and the required x64 widget helper (plus its optional d3d folder).
Source: "{#PayloadPath}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\WipoGram.exe"; WorkingDir: "{app}"
Name: "{autoprograms}\{#MyAppName}\Удалить {#MyAppName}"; Filename: "{uninstallexe}"
; Like Telegram Desktop: one desktop icon, which is a shortcut to the installed EXE.
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\WipoGram.exe"; WorkingDir: "{app}"

[Run]
Filename: "{app}\WipoGram.exe"; Description: "Запустить WipoGram"; Flags: postinstall nowait skipifsilent

[Code]
procedure CurStepChanged(CurStep: TSetupStep);
var
  OldDesktopArchive: String;
begin
  if CurStep = ssPostInstall then
  begin
    // Remove only the previous WipoGram portable archive if it was saved on the desktop.
    OldDesktopArchive := ExpandConstant('{userdesktop}\WipoGram-Desktop-win64.zip');
    if FileExists(OldDesktopArchive) then
    begin
      if not DeleteFile(OldDesktopArchive) then
        Log('Could not remove the old WipoGram desktop ZIP: ' + OldDesktopArchive);
    end;
  end;
end;

// Deliberately do not delete %APPDATA%\WipoGram Desktop on uninstall:
 // Local account/session data is preserved for a future reinstall.
