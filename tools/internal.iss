; EchoBridge 内部安装包（Windows x64）
; 由 tools/build_internal.py 调用：
;   ISCC.exe /Qp /DAppVersion=0.3.0 /DPayload=<临时目录> /O<输出目录> internal.iss
;
; 升级策略：
;   1. AppId 固定不变 → 新版本被识别为同一产品的升级，沿用上一版安装目录。
;   2. [InstallDelete] 先清掉程序目录 src（连 __pycache__ 一起），其余文件按
;      ignoreversion 逐个覆盖，不残留上一版的旧模块和旧字节码。
;   3. config.json 与 secrets\ 只在缺失时写入，卸载也不删除 → 云端 API Key、
;      Google 服务账号等凭证跨版本保留。
;   4. 上一版装在别的目录时，安装前把 config.json / secrets 搬到新目录。
;   5. 客户端自更新用 /SILENT 跑本脚本：装完由 [Run] 最后一行拉起新版本，
;      用户点一次「立即更新」之后不用再点第二次。

[Setup]
AppId=EchoBridge.Internal
AppName=EchoBridge
AppVersion={#AppVersion}
AppVerName=EchoBridge {#AppVersion}
AppPublisher=EchoBridge
DefaultDirName={localappdata}\Programs\EchoBridge
DefaultGroupName=EchoBridge
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputBaseFilename=EchoBridge-v{#AppVersion}-Windows-x64-Internal-Setup
SetupIconFile=..\src\echobridge\ui\echobridge.ico
UninstallDisplayIcon={app}\EchoBridge.exe
UninstallDisplayName=EchoBridge
Compression=lzma2/fast
SolidCompression=yes
DisableProgramGroupPage=yes
WizardStyle=modern
VersionInfoVersion={#AppVersion}.0
VersionInfoProductName=EchoBridge
VersionInfoProductVersion={#AppVersion}

; —— 原地覆盖安装 ——
; 升级时沿用上一版目录，不再让用户挑路径（选了新路径就变成两份安装、凭证分家）
UsePreviousAppDir=yes
UsePreviousGroup=yes
UsePreviousTasks=yes
DisableDirPage=auto
DirExistsWarning=no
; 覆盖前先让 Restart Manager 关掉正在运行的 EchoBridge，否则 pythonw.exe /
; Qt6*.dll / *.pyd 被占用，删除和覆盖都会失败
CloseApplications=yes
RestartApplications=no

[InstallDelete]
; 程序代码整目录重建：旧模块（如已下线的 sherpa_online.py）和运行时生成的
; __pycache__ 不会跟着新版本消失，留着会让 Python 读到旧字节码
Type: filesandordirs; Name: "{app}\src"
Type: files; Name: "{app}\local-profile.json"

[Files]
Source: "{#Payload}\*"; DestDir: "{app}"; Excludes: "config.json,secrets\*"; Flags: recursesubdirs ignoreversion
; 用户凭证：只在缺失时落盘，升级与卸载都不动它
Source: "{#Payload}\config.json"; DestDir: "{app}"; Flags: onlyifdoesntexist uninsneveruninstall
Source: "{#Payload}\secrets\*"; DestDir: "{app}\secrets"; Flags: onlyifdoesntexist uninsneveruninstall recursesubdirs skipifsourcedoesntexist

[Icons]
Name: "{userprograms}\EchoBridge\EchoBridge"; Filename: "{app}\EchoBridge.exe"; WorkingDir: "{app}"
Name: "{userprograms}\EchoBridge\本地模型配置"; Filename: "{app}\runtime\pythonw.exe"; Parameters: "-m echobridge.model_setup"; WorkingDir: "{app}"; IconFilename: "{app}\EchoBridge.exe"

[Run]
; 升级与静默安装：只按 local-profile.json 重新检测模型路径，不弹窗打扰
Filename: "{app}\runtime\pythonw.exe"; Parameters: "-m echobridge.model_setup --apply"; WorkingDir: "{app}"; Flags: runhidden waituntilterminated; StatusMsg: "正在检测本地模型…"; Check: IsUpgrade or WizardSilent
; 首次安装：打开配置窗口，方便选择 GGUF 所在目录
Filename: "{app}\runtime\pythonw.exe"; Parameters: "-m echobridge.model_setup"; WorkingDir: "{app}"; Flags: waituntilterminated; Check: (not IsUpgrade) and (not WizardSilent)
Filename: "{app}\EchoBridge.exe"; Description: "启动 EchoBridge"; Flags: nowait postinstall skipifsilent
; 静默自更新（客户端 /SILENT）：用户只点了「立即更新」一次，装完必须自己回来。
; postinstall 那行带 skipifsilent，不能指望它——它只在有向导页时执行。
Filename: "{app}\EchoBridge.exe"; Flags: nowait; Check: WizardSilent and IsUpgrade

[Code]
var
  PreviousDir: String;
  PreviousVersion: String;

function UninstallKey: String;
begin
  Result := 'Software\Microsoft\Windows\CurrentVersion\Uninstall\EchoBridge.Internal_is1';
end;

function InitializeSetup: Boolean;
begin
  Result := True;
  PreviousDir := '';
  PreviousVersion := '';
  if RegQueryStringValue(HKCU, UninstallKey, 'InstallLocation', PreviousDir) then
    if (PreviousDir <> '') and not DirExists(PreviousDir) then
      PreviousDir := '';
  RegQueryStringValue(HKCU, UninstallKey, 'DisplayVersion', PreviousVersion);
end;

function IsUpgrade: Boolean;
begin
  Result := PreviousDir <> '';
end;

procedure CopyTree(const Source, Target: String);
var
  FindRec: TFindRec;
  Src, Dst: String;
begin
  if not FindFirst(AddBackslash(Source) + '*', FindRec) then
    Exit;
  try
    repeat
      if (FindRec.Name <> '.') and (FindRec.Name <> '..') then
      begin
        Src := AddBackslash(Source) + FindRec.Name;
        Dst := AddBackslash(Target) + FindRec.Name;
        if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
        begin
          ForceDirectories(Dst);
          CopyTree(Src, Dst);
        end
        else if not FileExists(Dst) then
          FileCopy(Src, Dst, False);
      end;
    until not FindNext(FindRec);
  finally
    FindClose(FindRec);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Target: String;
begin
  Result := '';
  NeedsRestart := False;
  if not IsUpgrade then
    Exit;
  Target := ExpandConstant('{app}');
  { 注册表里的 InstallLocation 带尾随反斜杠，比较前先削平 }
  if CompareText(RemoveBackslashUnlessRoot(PreviousDir), Target) = 0 then
    Exit;
  { 目标目录里已经有一份安装时以它为准，别把别处的凭证盖过来 }
  if DirExists(Target) then
    Exit;
  ForceDirectories(Target);
  if FileExists(AddBackslash(PreviousDir) + 'config.json') then
    FileCopy(AddBackslash(PreviousDir) + 'config.json',
             AddBackslash(Target) + 'config.json', False);
  if DirExists(AddBackslash(PreviousDir) + 'secrets') then
    CopyTree(AddBackslash(PreviousDir) + 'secrets', AddBackslash(Target) + 'secrets');
end;
