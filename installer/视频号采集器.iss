; 由 build_installer.ps1 提供版本号并校验打包目录。
#ifndef AppVersion
  #error "请运行 build_installer.ps1 并传入应用版本。"
#endif

#define AppName "视频号采集器"
#define AppExe AppName + ".exe"
#define AppDist "..\dist\" + AppName
#define RepoURL "https://github.com/blue735/wechat-channels-downloader"

[Setup]
AppId={{5C1E9B7A-3D2F-4A68-8F1C-B0E4A7D95C31}
AppName={#AppName}
AppVersion={#AppVersion}
VersionInfoVersion={#AppVersion}
AppPublisher=blue735
VersionInfoDescription=视频号采集器安装程序
AppPublisherURL={#RepoURL}
AppSupportURL={#RepoURL}/issues
AppUpdatesURL={#RepoURL}/releases/latest
DefaultDirName={localappdata}\{#AppName}
DefaultGroupName={#AppName}
PrivilegesRequired=lowest
UsePreviousAppDir=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=..\dist_installer
OutputBaseFilename=wechat-channels-downloader-v{#AppVersion}-windows-x64-setup
SetupIconFile=..\app.ico
UninstallDisplayIcon={app}\{#AppExe}
WizardStyle=modern
Compression=lzma2
SolidCompression=yes
DisableProgramGroupPage=yes
CloseApplications=yes
RestartApplications=no

[Languages]
#ifexist AddBackslash(CompilerPath) + "Languages\ChineseSimplified.isl"
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"
#else
#ifexist AddBackslash(CompilerPath) + "Languages\Unofficial\ChineseSimplified.isl"
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\Unofficial\ChineseSimplified.isl"
#endif
#endif
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; Flags: unchecked

[Files]
; 只安装构建产物。用户运行后生成的 data 和 downloads 始终由用户保留。
Source: "{#AppDist}\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#AppDist}\_internal\*"; DestDir: "{app}\_internal"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#AppDist}\LICENSE.txt"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#AppDist}\third-party-licenses\*.txt"; DestDir: "{app}\third-party-licenses"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; WorkingDir: "{app}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; WorkingDir: "{app}"; Flags: postinstall nowait skipifsilent unchecked
