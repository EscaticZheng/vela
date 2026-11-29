; Vela 安装程序（NSIS，Modern UI 2）。由 build-win.sh 调 makensis 生成，参数：
;   /DVERSION=0.1.0  /DSRCDIR=<打好的 Vela-win32-x64 目录>  /DOUTFILE=<输出路径>  /DFILELIST=<顶层文件清单.nsh>
;
; 为什么不用 electron-builder 的一键安装：它把整个程序压成一个包、一步解压，实机上进度条卡一分钟不动、看不出在干嘛，
; 也不能选位置。这里逐个文件写出（进度条按字节走、详情里一行一个文件），有选位置页和完成页。
; 默认装到用户目录、不要管理员权限：办公机的普通用户多半没有。

Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"
!include "FileFunc.nsh"
!include "${FILELIST}"   ; 定义 VELA_REMOVE_FILES：安装清单里的顶层文件 / 目录，覆盖安装和卸载都只删这些

!define APP "Vela"
!define APPNAME "轻舟"
!define WINTITLE "轻舟 · Vela"
!define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP}"
!define UNINSTALLER "卸载 Vela.exe"

Name "${APPNAME}"
Caption "安装 ${APPNAME} ${VERSION}"
OutFile "${OUTFILE}"
InstallDir "$LOCALAPPDATA\Programs\${APPNAME}"
InstallDirRegKey HKCU "Software\${APP}" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
ShowInstDetails show
ShowUninstDetails show
BrandingText "${APPNAME} ${VERSION}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey /LANG=2052 "ProductName" "${APPNAME}"
VIAddVersionKey /LANG=2052 "FileDescription" "${APPNAME} 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "ProductVersion" "${VERSION}"
VIAddVersionKey /LANG=2052 "CompanyName" "Vela Contributors"
VIAddVersionKey /LANG=2052 "LegalCopyright" "Vela Contributors"

!define MUI_ICON "build/icon.ico"
!define MUI_UNICON "build/icon.ico"
; 欢迎页 / 完成页左侧那张图。不给的话是 NSIS 自带的那张，实机上看起来就是「默认安装程序」
!define MUI_WELCOMEFINISHPAGE_BITMAP "build/installer-sidebar.bmp"
!define MUI_ABORTWARNING
!define MUI_ABORTWARNING_TEXT "安装还没完成，确定要退出吗？"

!define MUI_WELCOMEPAGE_TITLE "安装 ${APPNAME}"
!define MUI_WELCOMEPAGE_TEXT "${APPNAME}（Vela）是装在你电脑上的桌面 AI 工作台：处理 Word / Excel / PPT / PDF、整理文件夹、执行例行任务、操作浏览器，也支持打开项目目录写代码与跑命令。$\r$\n$\r$\n兼容任意 OpenAI 接口模型（含本地模型与云端服务），数据存于本地。$\r$\n$\r$\n安装大约需要 1–3 分钟，不需要管理员权限。"
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipInUpdate
!insertmacro MUI_PAGE_WELCOME

!define MUI_DIRECTORYPAGE_TEXT_TOP "选择安装位置。默认装在你自己的用户目录里，不需要管理员权限；C 盘空间紧张可以改到 D 盘。程序约占 650 MB。"
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipInUpdate
!define MUI_PAGE_CUSTOMFUNCTION_LEAVE CheckInstDir
!insertmacro MUI_PAGE_DIRECTORY

!define MUI_INSTFILESPAGE_FINISHHEADER_TEXT "安装完成"
!define MUI_INSTFILESPAGE_FINISHHEADER_SUBTEXT "${APPNAME} 已经装好了。"
!insertmacro MUI_PAGE_INSTFILES

!define MUI_FINISHPAGE_TITLE "安装完成"
!define MUI_FINISHPAGE_TEXT "${APPNAME} 已经装在：$\r$\n$INSTDIR$\r$\n$\r$\n开始菜单里也能找到它。"
!define MUI_FINISHPAGE_RUN "$INSTDIR\Vela.exe"
!define MUI_FINISHPAGE_RUN_TEXT "现在运行 ${APPNAME}"
; 借「显示自述文件」这个复选框做「创建桌面快捷方式」，默认勾上
!define MUI_FINISHPAGE_SHOWREADME ""
!define MUI_FINISHPAGE_SHOWREADME_TEXT "在桌面创建快捷方式"
!define MUI_FINISHPAGE_SHOWREADME_FUNCTION CreateDesktopShortcut
!define MUI_PAGE_CUSTOMFUNCTION_PRE SkipInUpdate
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"

; 应用内升级（app/updater.js）带 /UPDATE /D=<原安装目录> 运行本程序：那时旧版正在退出，
; 等它退干净再装；只显示进度页（欢迎 / 选位置 / 完成页都跳过），装完自己打开新版
Var UpdateMode

Function .onInit
  StrCpy $UpdateMode 0
  ${GetParameters} $1
  ClearErrors
  ${GetOptions} $1 "/UPDATE" $2
  ${IfNot} ${Errors}
    StrCpy $UpdateMode 1
    Call WaitOldExit
    Return
  ${EndIf}
  ; 正在运行就先请用户关掉，否则覆盖文件会失败
  FindWindow $0 "Chrome_WidgetWin_1" "${WINTITLE}"
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONEXCLAMATION "${APPNAME} 正在运行，请先关掉它再安装。"
    Abort
  ${EndIf}
FunctionEnd

; 窗口关了不等于文件放开了：核心（python.exe）晚一两秒才退。能以写方式打开两个 exe 才算放开，最多等 60 秒
Function WaitOldExit
  StrCpy $3 0
  ${Do}
    FindWindow $0 "Chrome_WidgetWin_1" "${WINTITLE}"
    ${If} $0 == 0
      StrCpy $4 1
      ${If} ${FileExists} "$INSTDIR\Vela.exe"
        ClearErrors
        FileOpen $5 "$INSTDIR\Vela.exe" a
        ${If} ${Errors}
          StrCpy $4 0
        ${Else}
          FileClose $5
        ${EndIf}
      ${EndIf}
      ${If} ${FileExists} "$INSTDIR\resources\python\python.exe"
        ClearErrors
        FileOpen $5 "$INSTDIR\resources\python\python.exe" a
        ${If} ${Errors}
          StrCpy $4 0
        ${Else}
          FileClose $5
        ${EndIf}
      ${EndIf}
      ${If} $4 == 1
        Return
      ${EndIf}
    ${EndIf}
    IntOp $3 $3 + 1
    ${If} $3 >= 120
      MessageBox MB_RETRYCANCEL|MB_ICONEXCLAMATION "${APPNAME} 还没完全退出。$\r$\n$\r$\n请在任务栏或任务管理器里关掉 ${APPNAME}，然后点「重试」。" IDRETRY retry
      Abort
      retry:
      StrCpy $3 0
    ${EndIf}
    Sleep 500
  ${Loop}
FunctionEnd

Function SkipInUpdate
  ${If} $UpdateMode == 1
    Abort
  ${EndIf}
FunctionEnd

Function .onInstSuccess
  ${If} $UpdateMode == 1
    Exec '"$INSTDIR\Vela.exe"'
  ${EndIf}
FunctionEnd

Function CheckInstDir
  ; 选到 Program Files 这类要管理员权限的位置时，在这一页就说清楚，而不是装到一半报错
  ClearErrors
  CreateDirectory "$INSTDIR"
  FileOpen $0 "$INSTDIR\.vela-write-test" w
  ${If} ${Errors}
    MessageBox MB_OK|MB_ICONEXCLAMATION "没有权限写入这个位置：$\r$\n$INSTDIR$\r$\n$\r$\n请换一个文件夹，比如 D:\${APPNAME}，或者用默认位置。"
    Abort
  ${EndIf}
  FileClose $0
  Delete "$INSTDIR\.vela-write-test"
FunctionEnd

Function CreateDesktopShortcut
  Delete "$DESKTOP\${APP}.lnk"
  CreateShortcut "$DESKTOP\${APPNAME}.lnk" "$INSTDIR\Vela.exe" "" "$INSTDIR\Vela.exe" 0
FunctionEnd

Section "${APPNAME}" SecMain
  SectionIn RO
  ; 覆盖安装：先清掉上一版的程序文件（只删清单里的，不碰这个目录里用户自己的东西）
  ${If} ${FileExists} "$INSTDIR\Vela.exe"
    DetailPrint "正在清理旧版本…"
    SetDetailsPrint none
    !insertmacro VELA_REMOVE_FILES
    SetDetailsPrint both
  ${EndIf}

  DetailPrint "正在写入程序文件…"
  SetOutPath "$INSTDIR"
  File /r "${SRCDIR}/*.*"

  DetailPrint "正在创建快捷方式…"
  Delete "$SMPROGRAMS\${APP}.lnk"
  CreateShortcut "$SMPROGRAMS\${APPNAME}.lnk" "$INSTDIR\Vela.exe" "" "$INSTDIR\Vela.exe" 0
  WriteUninstaller "$INSTDIR\${UNINSTALLER}"

  WriteRegStr HKCU "Software\${APP}" "InstallDir" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayName" "${APPNAME}"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKCU "${UNINST_KEY}" "Publisher" "Vela Contributors"
  WriteRegStr HKCU "${UNINST_KEY}" "DisplayIcon" "$INSTDIR\Vela.exe"
  WriteRegStr HKCU "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKCU "${UNINST_KEY}" "UninstallString" '"$INSTDIR\${UNINSTALLER}"'
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "NoRepair" 1
  WriteRegDWORD HKCU "${UNINST_KEY}" "EstimatedSize" ${SIZE_KB}
  DetailPrint "完成"
  ${If} $UpdateMode == 1
    SetAutoClose true
  ${EndIf}
SectionEnd

Function un.onInit
  FindWindow $0 "Chrome_WidgetWin_1" "${WINTITLE}"
  ${If} $0 != 0
    MessageBox MB_OK|MB_ICONEXCLAMATION "${APPNAME} 正在运行，请先关掉它再卸载。"
    Abort
  ${EndIf}
FunctionEnd

Section "Uninstall"
  ; 只删安装清单里的东西：用户可能把它装进了一个还放着别的文件的目录
  !insertmacro VELA_REMOVE_FILES
  Delete "$INSTDIR\${UNINSTALLER}"
  RMDir "$INSTDIR"
  Delete "$SMPROGRAMS\${APP}.lnk"
  Delete "$SMPROGRAMS\${APPNAME}.lnk"
  Delete "$DESKTOP\${APP}.lnk"
  Delete "$DESKTOP\${APPNAME}.lnk"
  DeleteRegKey HKCU "${UNINST_KEY}"
  DeleteRegKey HKCU "Software\${APP}"
  ; 对话记录和设置在 %APPDATA%\vela-desktop，卸载不删：重装后还在
SectionEnd
