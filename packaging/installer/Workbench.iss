; All paths and release identifiers come from the guarded builder.
#ifndef PayloadDir
  #error PayloadDir must point to the sealed Workbench distribution
#endif
#ifndef CandidateVersion
  #error CandidateVersion is required
#endif
#ifndef CandidateOutput
  #error CandidateOutput is required
#endif

#ifdef NativeFixture
  #define Title "Local AI Workbench Native QA Fixture"
  #define ProductId "{{8E645D84-A4E7-405C-A3D4-99D5AC91DE8D}"
  #define InstallRegistry "Software\LocalAIWorkbenchNativeQA\Install"
  #define TrayMutex "Local\LocalAIWorkbench.NativeQA"
#else
  #define Title "Local AI Workbench"
  #define ProductId "{{42E8C1DC-F8AE-4766-BF4C-DF776FBC8BE9}"
  #define InstallRegistry "Software\LocalAIWorkbench\Install"
  #define TrayMutex "Local\LocalAIWorkbench.Tray.v1"
#endif
#define VersionFolder "versions\" + CandidateVersion

[Setup]
AppId={#ProductId}
AppName={#Title}
AppVersion={#CandidateVersion}
AppVerName={#Title} {#CandidateVersion}
AppPublisher=Local AI Workbench
AppPublisherURL=https://github.com/imanojkumar/local-ai-workbench
AppSupportURL=https://github.com/imanojkumar/local-ai-workbench/issues
VersionInfoVersion={#FileVersion}
VersionInfoDescription=Local AI Workbench Windows setup
DefaultDirName={localappdata}\Programs\{#Title}
DefaultGroupName={#Title}
UninstallDisplayIcon={app}\{#VersionFolder}\LocalAIWorkbench.exe
UninstallDisplayName={#Title}
UninstallLogMode=append
PrivilegesRequired=lowest
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
MinVersion=10.0.17763
WizardStyle=modern dynamic
DisableWelcomePage=no
DisableProgramGroupPage=yes
AllowNoIcons=yes
DisableDirPage=no
SetupIconFile={#PayloadDir}\_internal\assets\workbench.ico
InfoBeforeFile=notice.txt
OutputDir={#CandidateOutput}
OutputBaseFilename=LocalAIWorkbench-{#CandidateVersion}-win-x64-Setup
Compression=lzma2
SolidCompression=yes
AppMutex={#TrayMutex}
CloseApplications=no
RestartApplications=no
AllowCancelDuringInstall=yes
UsePreviousAppDir=yes
SetupLogging=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktop"; Description: "Create a desktop shortcut"; Flags: unchecked

[Files]
Source: "{#PayloadDir}\*"; DestDir: "{app}\{#VersionFolder}"; Flags: ignoreversion recursesubdirs createallsubdirs
#ifdef InnoLicense
Source: "{#InnoLicense}"; DestDir: "{app}\{#VersionFolder}\_internal\third-party"; DestName: "Inno-Setup-LICENSE.txt"; Flags: ignoreversion
#endif

#ifndef NativeFixture
[Icons]
Name: "{group}\Local AI Workbench"; Filename: "{app}\{#VersionFolder}\LocalAIWorkbench.exe"; WorkingDir: "{app}\{#VersionFolder}"
Name: "{autodesktop}\Local AI Workbench (Installed)"; Filename: "{app}\{#VersionFolder}\LocalAIWorkbench.exe"; WorkingDir: "{app}\{#VersionFolder}"; Tasks: desktop; Check: not WizardNoIcons
#endif

[Registry]
Root: HKCU; Subkey: "{#InstallRegistry}"; ValueType: string; ValueName: "Path"; ValueData: "{app}"; Flags: uninsdeletekey
Root: HKCU; Subkey: "{#InstallRegistry}"; ValueType: string; ValueName: "Version"; ValueData: "{#CandidateVersion}"
Root: HKCU; Subkey: "{#InstallRegistry}"; ValueType: string; ValueName: "PublicOrder"; ValueData: "{#FileVersion}"

#ifndef NativeFixture
[Run]
Filename: "{app}\{#VersionFolder}\LocalAIWorkbench.exe"; Description: "Launch Local AI Workbench and open first-run setup"; WorkingDir: "{app}\{#VersionFolder}"; Flags: postinstall nowait skipifsilent runasoriginaluser
Filename: "{app}\{#VersionFolder}\_internal\docs\quick-start\index.html"; Description: "Open the offline Quick Start"; Flags: postinstall shellexec nowait skipifsilent unchecked
#endif

[Code]
type
  TVersionParts = array[0..3] of Integer;

function ParseVersionOrder(Value: String; var Parts: TVersionParts): Boolean;
var
  Index, Separator, Digit: Integer;
  Token: String;
begin
  Result := False;
  for Index := 0 to 3 do
  begin
    Separator := Pos('.', Value);
    if Index < 3 then
    begin
      if Separator = 0 then Exit;
      Token := Copy(Value, 1, Separator - 1);
      Delete(Value, 1, Separator);
    end
    else Token := Value;
    if (Length(Token) < 1) or (Length(Token) > 5) then Exit;
    for Digit := 1 to Length(Token) do
      if (Token[Digit] < '0') or (Token[Digit] > '9') then Exit;
    Parts[Index] := StrToIntDef(Token, -1);
    if (Parts[Index] < 0) or (Parts[Index] > 65535) then Exit;
  end;
  Result := True;
end;

function CheckVersionTransition(): String;
var
  Registered, Previous: String;
  CurrentOrder, PreviousOrder: TVersionParts;
  Index: Integer;
begin
  Result := '';
  if not RegKeyExists(HKCU, '{#InstallRegistry}') then Exit;
  if (not RegQueryStringValue(HKCU, '{#InstallRegistry}', 'Version', Registered))
     or (not RegQueryStringValue(HKCU, '{#InstallRegistry}', 'PublicOrder', Previous))
     or (not ParseVersionOrder(Previous, PreviousOrder))
     or (not ParseVersionOrder('{#FileVersion}', CurrentOrder)) then
  begin
    Result := 'This installation requires the controlled migration or repair procedure. Existing Workbench files were preserved.';
    Exit;
  end;
  for Index := 0 to 3 do
  begin
    if CurrentOrder[Index] > PreviousOrder[Index] then Exit;
    if CurrentOrder[Index] < PreviousOrder[Index] then
    begin
      Result := 'Installing an older public Workbench version is disabled.';
      Exit;
    end;
  end;
  if CompareText(Registered, '{#CandidateVersion}') <> 0 then
    Result := 'This Workbench installation needs manual verification before repair.';
end;

function InitializeSetup(): Boolean;
var
  Problem: String;
begin
  Problem := CheckVersionTransition();
  Result := Problem = '';
  if not Result then SuppressibleMsgBox(Problem, mbError, MB_OK, IDOK);
end;

function WinGetFileAttributes(FileName: String): LongWord;
  external 'GetFileAttributesW@kernel32.dll stdcall';
function WinGetDriveType(RootPath: String): LongWord;
  external 'GetDriveTypeW@kernel32.dll stdcall';
function WinLastError(): LongWord;
  external 'GetLastError@kernel32.dll stdcall';

function IsLocalNonReparsePath(const Path: String): Boolean;
var
  Current, Parent: String;
  Attributes, ErrorCode, DriveType: LongWord;
begin
  Result := False;
  DriveType := WinGetDriveType(Copy(Path, 1, 3));
  if DriveType <> 3 then Exit;
  Current := Path;
  while Length(Current) > 3 do
  begin
    if (Current[Length(Current)] = '.') or (Current[Length(Current)] = ' ') then Exit;
    Attributes := WinGetFileAttributes(Current);
    if Attributes = $FFFFFFFF then
    begin
      ErrorCode := WinLastError();
      if (ErrorCode <> 2) and (ErrorCode <> 3) then Exit;
    end
    else if ((Attributes and $400) <> 0) or ((Attributes and $10) = 0) then Exit;
    Parent := ExtractFileDir(Current);
    if Parent = Current then Exit;
    Current := Parent;
  end;
  Result := True;
end;
function IsWithin(const Path, Parent: String): Boolean;
begin
  Result := Pos(LowerCase(AddBackslash(Parent)), LowerCase(AddBackslash(Path))) = 1;
end;

function DirectoryHasFiles(const Directory: String): Boolean;
var
  Entry: TFindRec;
begin
  Result := False;
  if FindFirst(AddBackslash(Directory) + '*', Entry) then
  try
    repeat
      if (Entry.Name <> '.') and (Entry.Name <> '..') then
      begin
        Result := True;
        Exit;
      end;
    until not FindNext(Entry);
  finally
    FindClose(Entry);
  end;
end;

function ValidateTarget(): String;
var
  Destination, Raw, Previous, UserData, Models, PublicData: String;
  FreeMB, TotalMB: Cardinal;
begin
  Result := '';
  Raw := RemoveBackslashUnlessRoot(WizardDirValue);
  Destination := RemoveBackslashUnlessRoot(ExpandFileName(Raw));
  UserData := ExpandConstant('{localappdata}\LocalAIWorkbench');
  Models := GetEnv('OLLAMA_MODELS');
  PublicData := GetEnv('PUBLIC');
  if (Length(Destination) < 4) or (Copy(Destination, 2, 2) <> ':\') then
    Result := 'Choose a folder on a local drive.'
  else if (CompareText(Raw, Destination) <> 0) or (Pos(':', Copy(Raw, 3, Length(Raw))) > 0)
       or not IsLocalNonReparsePath(Destination)
       or not IsLocalNonReparsePath(Destination + '\{#VersionFolder}') then
    Result := 'Choose a canonical local folder without junctions, reparse points or restricted paths.'
  else if IsWithin(Destination, UserData) or IsWithin(UserData, Destination)
       or IsWithin(Destination, ExpandConstant('{win}'))
       or IsWithin(Destination, ExpandConstant('{commonpf}'))
       or IsWithin(Destination, ExpandConstant('{commonpf32}'))
       or IsWithin(Destination, ExpandConstant('{commonappdata}'))
       or ((PublicData <> '') and IsWithin(Destination, PublicData))
       or ((Models <> '') and (IsWithin(Destination, Models) or IsWithin(Models, Destination))) then
    Result := 'Choose an application folder separate from system, shared, Workbench and model data.'
  else if not GetSpaceOnDisk(Destination, True, FreeMB, TotalMB) or (FreeMB < {#PayloadMiB}) then
    Result := 'Choose a local drive with enough available space for Workbench.'
  else if RegQueryStringValue(HKCU, '{#InstallRegistry}', 'Path', Previous) then
  begin
    if CompareText(Destination, RemoveBackslashUnlessRoot(Previous)) <> 0 then
      Result := 'Use the existing installation location for an upgrade or repair.';
  end
  else if DirectoryHasFiles(Destination) then
    Result := 'Choose an empty or new folder for this installation.';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Problem: String;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    Problem := ValidateTarget();
    Result := Problem = '';
    if not Result then
      SuppressibleMsgBox(Problem, mbError, MB_OK, IDOK);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := CheckVersionTransition();
  if Result = '' then Result := ValidateTarget();
end;

function UpdateReadyMemo(Space, NewLine, MemoUserInfoInfo, MemoDirInfo,
  MemoTypeInfo, MemoComponentsInfo, MemoGroupInfo, MemoTasksInfo: String): String;
var
  FreeMB, TotalMB: Cardinal;
begin
  Result := MemoDirInfo + NewLine + NewLine + MemoTasksInfo;
  Result := Result + NewLine + 'Workbench payload: {#PayloadMiB} MiB';
  if GetSpaceOnDisk(WizardDirValue, True, FreeMB, TotalMB) then
    Result := Result + NewLine + 'Available on application drive: ' + IntToStr(FreeMB) + ' MiB';
  Result := Result + NewLine + NewLine +
    'Ollama, model storage, and hardware advice are available in first-run setup.';
end;
