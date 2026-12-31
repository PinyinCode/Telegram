; Tao bo cai dat cho Smart Hoc Tap (Inno Setup 6 hoac 7)
#include "version.iss"

[Setup]
AppId=GocHocTap
AppName=Smart Học Tập
AppVersion={#VER}
DefaultDirName={localappdata}\Programs\GocHocTap
DisableProgramGroupPage=yes
DisableDirPage=yes
PrivilegesRequired=lowest
OutputDir=installer
OutputBaseFilename=SmartHocTap-Setup
SetupIconFile=icon.ico
UninstallDisplayIcon={app}\SmartHocTap.exe
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Tasks]
Name: "desktopicon"; Description: "Tạo biểu tượng ngoài màn hình"
Name: "autostart"; Description: "Tự chạy khi bật máy (để nhận tin)"

[InstallDelete]
Type: files; Name: "{app}\GocHocTap.exe"
Type: files; Name: "{userprograms}\Góc học tập.lnk"
Type: files; Name: "{userdesktop}\Góc học tập.lnk"

[Files]
Source: "dist\SmartHocTap\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{userprograms}\Smart Học Tập"; Filename: "{app}\SmartHocTap.exe"
Name: "{userdesktop}\Smart Học Tập"; Filename: "{app}\SmartHocTap.exe"; Tasks: desktopicon

[Registry]
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "GocHocTap"; ValueData: """{app}\SmartHocTap.exe"" --background"; Tasks: autostart; Flags: uninsdeletevalue

[Run]
Filename: "{app}\SmartHocTap.exe"; Description: "Mở Smart Học Tập"; Flags: nowait postinstall skipifsilent
Filename: "{app}\SmartHocTap.exe"; Parameters: "{param:BG}"; Flags: nowait; Check: WizardSilent

[Code]
procedure StopApp;
var
  Code: Integer;
begin
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM SmartHocTap.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM GocHocTap.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
  Exec(ExpandConstant('{sys}\taskkill.exe'), '/F /IM telegram_viewer.exe', '', SW_HIDE, ewWaitUntilTerminated, Code);
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  StopApp;
  Result := '';
end;

procedure CurUninstallStepChanged(Step: TUninstallStep);
begin
  if Step = usUninstall then
  begin
    StopApp;
    RegDeleteValue(HKCU, 'Software\Microsoft\Windows\CurrentVersion\Run', 'GocHocTap');
  end;
  if (Step = usPostUninstall) and not UninstallSilent then
    if MsgBox('Xoá luôn tin nhắn, tệp đã tải và phiên đăng nhập Telegram trên máy này?', mbConfirmation, MB_YESNO or MB_DEFBUTTON2) = IDYES then
      DelTree(ExpandConstant('{localappdata}\GocHocTap'), True, True, True);
end;
