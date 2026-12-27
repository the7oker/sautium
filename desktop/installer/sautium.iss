; Sautium — Inno Setup 6 script.
;
; Compiled by desktop/build_windows.py, which stages everything [Files] names
; into build\windows and passes the defines below. From the Inno Setup IDE it
; compiles too, after a `--stage-only` run, with the defaults.
;
; The installer is a carrier: a private CPython, a MinGit and a snapshot of
; the tree. Sautium itself is cloned on first run (bootstrap.py), so a new
; Setup.exe is only ever a new runtime — see build_windows.py.

#ifndef StageDir
  #define StageDir "..\..\build\windows"
#endif
#ifndef Version
  #define Version "0.0.0"
#endif
#ifndef OutputDir
  #define OutputDir "..\..\dist"
#endif

[Setup]
; Stable across versions: it is how Setup finds the previous install to
; upgrade and how Apps & Features lists exactly one Sautium.
AppId={{7F0C3D3E-5B1C-4E9A-9C8E-2D6C5A1F0B77}
AppName=Sautium
AppVersion={#Version}
AppPublisher=Sautium
; MIRRORED: desktop/utils.py SITE_URL (Inno cannot read it from there).
AppPublisherURL=https://sautium.net
AppSupportURL=https://github.com/the7oker/sautium/issues
AppUpdatesURL=https://sautium.net/download
; Per-user, never elevated: the runtime under {app} has to stay writable —
; pip installs the launcher's packages into it — and an unsigned installer
; asking for administrator rights is the worst first impression Windows can
; give. No override to a per-machine install for the same reason.
PrivilegesRequired=lowest
DefaultDirName={userpf}\Sautium
DisableProgramGroupPage=yes
OutputDir={#OutputDir}
OutputBaseFilename=Sautium-{#Version}-Setup
SetupIconFile={#StageDir}\Sautium.ico
UninstallDisplayIcon={app}\Sautium.ico
UninstallDisplayName=Sautium
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
MinVersion=10.0
; The launcher holds this mutex (desktop/utils.py); Setup and Uninstall wait
; for it to go before touching the runtime it runs from.
AppMutex=SautiumLauncher
InfoAfterFile={#StageDir}\First launch.txt

[Files]
Source: "{#StageDir}\runtime\*"; DestDir: "{app}\runtime"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#StageDir}\git\*"; DestDir: "{app}\git"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#StageDir}\payload\*"; DestDir: "{app}\payload"; Flags: recursesubdirs createallsubdirs ignoreversion
Source: "{#StageDir}\bootstrap.py"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#StageDir}\Sautium.ico"; DestDir: "{app}"; Flags: ignoreversion

[InstallDelete]
; An upgrade lays the three trees down fresh: pip's packages and bytecode
; caches in the old runtime, files an older payload had — all go with them.
; The bootstrap finds its dependency marker gone and reinstalls the
; launcher's packages on the next start.
Type: filesandordirs; Name: "{app}\runtime"
Type: filesandordirs; Name: "{app}\git"
Type: filesandordirs; Name: "{app}\payload"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Icons]
; Sautium.exe is the runtime's pythonw under the app's name (build_windows.py).
; The AppUserModelID is the one the launcher sets on its own process
; (desktop/utils.py), so a pinned shortcut and the running window share a
; taskbar button.
Name: "{userprograms}\Sautium"; Filename: "{app}\runtime\Sautium.exe"; Parameters: """{app}\bootstrap.py"""; WorkingDir: "{app}"; IconFilename: "{app}\Sautium.ico"; AppUserModelID: "Sautium.Launcher"
Name: "{userdesktop}\Sautium"; Filename: "{app}\runtime\Sautium.exe"; Parameters: """{app}\bootstrap.py"""; WorkingDir: "{app}"; IconFilename: "{app}\Sautium.ico"; AppUserModelID: "Sautium.Launcher"; Tasks: desktopicon

[Run]
Filename: "{app}\runtime\Sautium.exe"; Parameters: """{app}\bootstrap.py"""; WorkingDir: "{app}"; Description: "{cm:LaunchProgram,Sautium}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
; pip's packages and __pycache__ are not Setup's files; take the folder whole.
Type: filesandordirs; Name: "{app}"

[Code]
// The uninstaller removes the program. The node — database, settings,
// account key, the app's own clone with the components it downloaded — is
// the user's, so it asks; a silent uninstall keeps it.

// The junction to the data folder the launcher made where the disk keeps no
// short names (desktop/pg_path.py), '' where it made none.
function DataLink(DataDir: String): String;
var
  Link: AnsiString;
begin
  Result := '';
  if LoadStringFromFile(DataDir + '\ascii-path', Link) and DirExists(Trim(String(Link))) then
    Result := Trim(String(Link));
end;

procedure StopCluster(DataDir: String);
var
  ResultCode: Integer;
  Named, PgCtl, PgData: String;
begin
  // Never delete a data directory under a live postmaster: it keeps running
  // against nothing and holds the port for the next install. pg_ctl takes
  // ASCII names alone, as the launcher gives it.
  Named := DataLink(DataDir);
  if Named = '' then
    Named := GetShortName(DataDir);
  PgCtl := Named + '\app\pgsql\bin\pg_ctl.exe';
  PgData := Named + '\pgdata';
  if FileExists(PgCtl) and FileExists(PgData + '\PG_VERSION') then
    Exec(PgCtl, '-D "' + PgData + '" -m fast stop', '', SW_HIDE,
         ewWaitUntilTerminated, ResultCode);
end;

procedure RemoveTree(Dir: String);
var
  ResultCode: Integer;
begin
  // rmdir, not DelTree: git marks its pack files read-only and DelTree stops
  // at the first one.
  if DirExists(Dir) then
    Exec(ExpandConstant('{cmd}'), '/c rmdir /s /q "' + Dir + '"', '', SW_HIDE,
         ewWaitUntilTerminated, ResultCode);
end;

procedure RemoveDataLink(DataDir: String);
var
  Link: String;
begin
  Link := DataLink(DataDir);
  if Link <> '' then
  begin
    // the junction alone, never what it leads to
    RemoveDir(Link);
    RemoveDir(ExtractFileDir(Link));
  end;
end;

// A word in PowerShell's single quotes: it reads four more characters as one,
// and a folder may hold any of the five.
function Quoted(Word: String): String;
var
  I: Integer;
begin
  Result := '''';
  for I := 1 to Length(Word) do
  begin
    if Pos(Word[I], '''' + #$2018 + #$2019 + #$201A + #$201B) > 0 then
      Result := Result + Word[I];
    Result := Result + Word[I];
  end;
  Result := Result + '''';
end;

// Out go the rules of this installation's two programs, the answers to
// Windows' own question about them among those (a Block of its left behind
// would shut out a reinstall), and what a launcher before 2026-12 made by port
// alone. A Docker node's rule on the same computer (docs/DOCKER.md) bears the
// same kind of name and stays, as do the rules of another account's programs;
// those by port alone name no program, and go whoever's launcher made them.
function FirewallSweep(Python, Launcher: String): String;
begin
  Result :=
    'Get-NetFirewallRule -DisplayName ''Sautium (*'' -ErrorAction SilentlyContinue | Where-Object { ' +
    '$_.DisplayName -ne ''Sautium (TCP 8800)'' -and ($_ | Get-NetFirewallApplicationFilter).Program -eq ''Any'' } | ' +
    'Remove-NetFirewallRule; ' +
    'foreach ($p in ' + Quoted(Python) + ', ' + Quoted(Launcher) + ') { & ' + Quoted(ExpandConstant('{sys}\netsh.exe')) +
    ' advfirewall firewall delete rule name=all dir=in (''program='' + $p) }';
end;

procedure RemoveFirewallRules();
var
  ResultCode: Integer;
begin
  // The launcher made them with one elevation of its own; taking them out
  // needs one more. Declining leaves the rules and finishes the uninstall.
  ShellExec('runas', ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    '-NoProfile -NonInteractive -WindowStyle Hidden -Command "' +
    FirewallSweep(ExpandConstant('{localappdata}\Sautium\app\python312\python.exe'),
                  ExpandConstant('{app}\runtime\Sautium.exe')) + '"',
    '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir, ConfigDir, CertDir: String;
begin
  if CurUninstallStep <> usUninstall then
    exit;
  // The elevation prompt would stall a silent uninstall with nobody to answer it.
  if not UninstallSilent then
    RemoveFirewallRules();
  DataDir := ExpandConstant('{localappdata}\Sautium');
  ConfigDir := ExpandConstant('{userappdata}\Sautium');
  CertDir := ExpandConstant('{%USERPROFILE}\.sautium');
  if SuppressibleMsgBox(
       'Also delete the database, settings, account key and the backups made on this computer?' + #13#10#13#10 +
       DataDir + #13#10 + ConfigDir + #13#10 + CertDir + #13#10#13#10 +
       'Choose No to keep them for a later reinstall.',
       mbConfirmation, MB_YESNO or MB_DEFBUTTON2, IDNO) = IDYES then
  begin
    StopCluster(DataDir);
    RemoveDataLink(DataDir);
    RemoveTree(DataDir);
    RemoveTree(ConfigDir);
    RemoveTree(CertDir);
  end;
end;
