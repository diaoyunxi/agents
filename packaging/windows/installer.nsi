; Agents Windows 安装器（NSIS，makensis 编译为一个 .exe）
; 由 .github/workflows/windows.yml 通过 /D 传入：
;   PKG_DIR  待打包目录（embeddable Python + 源码 + 启动脚本）
;   OUT      输出 exe 路径
;   VERSION  版本号
;   ARCH     amd64 / arm64
;   ICON     .ico 路径
;
; 安装到用户目录而非 Program Files：程序目录需要写 config.json / chat/ /
; worker 快照，免管理员权限；包内 python.exe 作为 sys.executable，
; 每对话 agent 子进程与内置 WebView 窗口沿用现有 spawn 逻辑，不改业务代码。

!include "MUI2.nsh"

Name "Agents ${VERSION} (${ARCH})"
OutFile "${OUT}"
InstallDir "$LOCALAPPDATA\Agents"
RequestExecutionLevel user
SetCompressor /SOLID lzma
!define MUI_ICON "${ICON}"
!define MUI_UNICON "${ICON}"
!define MUI_ABORTWARNING

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!define MUI_FINISHPAGE_NOAUTOCLOSE
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Section "Agents"
  SetOutPath "$INSTDIR"
  ; /r 保留 python\、web\、tools\、skills\、spec\ 等完整目录结构
  File /r "${PKG_DIR}\*"
  File /oname=Agents.ico "${ICON}"

  ; 应用入口：agents.cmd 自带 cd /d %~dp0，同架构 embeddable Python 跑 main.py，
  ; 前台服务线程 + 内置 WebView 窗口；控制台保留用于显示首次初始账号与密码。
  ; 另给一个无控制台入口（pythonw.exe），配置完成后可不再显示黑窗。
  CreateDirectory "$SMPROGRAMS\Agents"
  CreateShortCut "$SMPROGRAMS\Agents\Agents.lnk" \
    "$INSTDIR\agents.cmd" "" "$INSTDIR\Agents.ico" 0 SW_SHOWNORMAL
  CreateShortCut "$SMPROGRAMS\Agents\Agents (no console).lnk" \
    "$INSTDIR\python\pythonw.exe" '"$INSTDIR\main.py"' \
    "$INSTDIR\Agents.ico" 0 SW_SHOWMINIMIZED
  CreateShortCut "$DESKTOP\Agents.lnk" \
    "$INSTDIR\agents.cmd" "" "$INSTDIR\Agents.ico" 0 SW_SHOWNORMAL

  ; 安装说明
  FileOpen $0 "$INSTDIR\README-INSTALL.txt" w
  FileWrite $0 "Agents ${VERSION} (${ARCH}) $\r$\n"
  FileWrite $0 "Start from the Start Menu / desktop shortcut 'Agents'.$\r$\n"
  FileWrite $0 "The first launch prints the initial account and random password in the console;$\r$\n"
  FileWrite $0 "the built-in window opens once the local port is ready.$\r$\n"
  FileWrite $0 "For headless service: agents.cmd daemon start$\r$\n"
  FileClose $0

  WriteUninstaller "$INSTDIR\uninstall.exe"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agents" \
    "DisplayName" "Agents ${VERSION} (${ARCH})"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agents" \
    "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agents" \
    "DisplayIcon" "$INSTDIR\Agents.ico"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agents" \
    "Publisher" "diaoyunxi"
  WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agents" \
    "DisplayVersion" "${VERSION}"
SectionEnd

Section "Uninstall"
  Delete "$SMPROGRAMS\Agents\Agents.lnk"
  Delete "$SMPROGRAMS\Agents\Agents (no console).lnk"
  Delete "$DESKTOP\Agents.lnk"
  RMDir "$SMPROGRAMS\Agents"
  Delete "$INSTDIR\uninstall.exe"
  RMDir /r "$INSTDIR"
  DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\Agents"
SectionEnd
