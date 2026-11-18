Unicode true
!include "MUI2.nsh"
!include "LogicLib.nsh"

!define APPNAME "ZCode"
!define APPVERSION "3.16.3"
!define APPEXE "ZCode.exe"
!define SOURCE "D:\BaiduNetdiskDownload\ZCode"

Name "${APPNAME} ${APPVERSION}"
OutFile "E:\警务遥感\dist\ZCode-Setup-3.16.3.exe"
InstallDir "$LOCALAPPDATA\Programs\ZCode"
InstallDirRegKey HKCU "Software\ZCode" "InstallDir"
RequestExecutionLevel user
SetCompressor /SOLID lzma
SetCompressorDictSize 64
CRCCheck on
XPStyle on

VIProductVersion "3.16.3.8992"
VIAddVersionKey /LANG=2052 "ProductName" "ZCode"
VIAddVersionKey /LANG=2052 "CompanyName" "ZCode"
VIAddVersionKey /LANG=2052 "FileDescription" "ZCode 安装程序"
VIAddVersionKey /LANG=2052 "FileVersion" "3.16.3.8992"
VIAddVersionKey /LANG=2052 "ProductVersion" "3.16.3"

!define MUI_ABORTWARNING
!define MUI_ICON "${SOURCE}\uninstallerIcon.ico"
!define MUI_UNICON "${SOURCE}\uninstallerIcon.ico"
!define MUI_FINISHPAGE_RUN "$INSTDIR\${APPEXE}"
!define MUI_FINISHPAGE_RUN_TEXT "启动 ZCode"
!define MUI_FINISHPAGE_LINK "ZCode 已安装到 $INSTDIR"
!define MUI_FINISHPAGE_LINK_LOCATION "$INSTDIR"

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "SimpChinese"
!insertmacro MUI_LANGUAGE "English"

BrandingText "ZCode ${APPVERSION}"

Function .onInit
    StrCpy $INSTDIR "$LOCALAPPDATA\Programs\ZCode"
FunctionEnd

Section "ZCode" SecMain
    SetShellVarContext current
    SetOutPath "$INSTDIR"

    ; 如果 ZCode 正在运行，文件会被占用。提示用户先关闭，不自动结束进程。
    nsExec::ExecToStack 'cmd /c tasklist /FI "IMAGENAME eq ZCode.exe" /NH | find /I "ZCode.exe"'
    Pop $0
    Pop $1
    ${If} $0 == 0
        MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION "检测到 ZCode 正在运行。$\r$\n请先完全退出 ZCode（包括托盘图标），再继续安装。" IDOK retry IDCANCEL abort
        retry:
        nsExec::ExecToStack 'cmd /c tasklist /FI "IMAGENAME eq ZCode.exe" /NH | find /I "ZCode.exe"'
        Pop $0
        Pop $1
        ${If} $0 == 0
            MessageBox MB_ICONSTOP "ZCode 仍在运行，安装已取消。"
            Abort
        ${EndIf}
        Goto continue
        abort:
        Abort
    ${EndIf}
    continue:

    File /r /x "Uninstall ZCode.exe" /x ".zcode-install-manifest" "${SOURCE}\*.*"

    WriteUninstaller "$INSTDIR\Uninstall.exe"
    CreateDirectory "$SMPROGRAMS\ZCode"
    CreateShortCut "$SMPROGRAMS\ZCode\ZCode.lnk" "$INSTDIR\${APPEXE}" "" "$INSTDIR\${APPEXE}" 0
    CreateShortCut "$DESKTOP\ZCode.lnk" "$INSTDIR\${APPEXE}" "" "$INSTDIR\${APPEXE}" 0

    WriteRegStr HKCU "Software\ZCode" "InstallDir" "$INSTDIR"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "DisplayName" "ZCode"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "DisplayVersion" "${APPVERSION}"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "Publisher" "ZCode"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "DisplayIcon" "$INSTDIR\${APPEXE}"
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "UninstallString" '"$INSTDIR\Uninstall.exe"'
    WriteRegStr HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "QuietUninstallString" '"$INSTDIR\Uninstall.exe" /S'
    WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "NoModify" 1
    WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "NoRepair" 1
    WriteRegDWORD HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode" "EstimatedSize" 819200
SectionEnd

Section "Uninstall"
    SetShellVarContext current
    Delete "$DESKTOP\ZCode.lnk"
    Delete "$SMPROGRAMS\ZCode\ZCode.lnk"
    RMDir "$SMPROGRAMS\ZCode"

    DeleteRegKey HKCU "Software\Microsoft\Windows\CurrentVersion\Uninstall\ZCode"
    DeleteRegKey HKCU "Software\ZCode"

    RMDir /r "$INSTDIR"
SectionEnd