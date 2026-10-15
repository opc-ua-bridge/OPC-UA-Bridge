@echo off
chcp 936>nul
setlocal EnableDelayedExpansion
title 位点清单同步

set "BRIDGE=C:\Users\Administrator\WorkBuddy\2026-05-21-10-09-10\OPC-UA-Bridge\opcua_api_bridge"
set "PY=D:\opcua_venv\Scripts\python.exe"
set "TMP=%TEMP%\opcua_sync_menu.txt"
set "SELF=%~f0"
set "ARG1=%~1"

rem ---------- 自动提升为管理员权限 ----------
net session >nul 2>&1
if not errorlevel 1 goto :GOT_ADMIN
echo.
echo   当前不是管理员权限，正在申请...
echo   （请在弹出的窗口点「是」）
if defined ARG1 (
    powershell -NoProfile -Command "Start-Process -FilePath 'cmd.exe' -ArgumentList '/c',('\"' + '%SELF%' + '\"' + ' ' + '\"%ARG1%\"') -Verb RunAs" 2>nul
) else (
    powershell -NoProfile -Command "Start-Process -FilePath 'cmd.exe' -ArgumentList '/c',('\"' + '%SELF%' + '\"\"') -Verb RunAs" 2>nul
)
if errorlevel 1 (
    echo   [失败] 无法获取管理员权限。
    echo.
    echo   请右键本 bat 选择「以管理员身份运行」。
    echo.
    pause
    exit /b 1
)
exit /b 0

:GOT_ADMIN
cd /d "%BRIDGE%"

set "TABLE=%ARG1%"
if "%TABLE%"=="" set "TABLE=%BRIDGE%\config\位点清单.xlsx"

echo ============================================
echo    位点清单同步  [管理员]
echo ============================================
echo    表格：%TABLE%
echo --------------------------------------------
if not exist "%TABLE%" (
    echo   [错误] 找不到表格文件！
    echo.
    echo   请把位点清单 Excel 直接拖到本 bat 上运行。
    echo.
    pause
    exit /b 1
)

echo.
echo [1/4] 选择要纳入订阅的分组
echo --------------------------------------------
"%PY%" scripts\group_menu.py "%TABLE%" > "%TMP%"
type "%TMP%"
del /q "%TMP%" >nul 2>&1
echo --------------------------------------------
set "PICK="
set /p "PICK=   请输入编号（多个用逗号分隔，如 C 或 2,3） > "

if "%PICK%"=="" (
    echo   未选择订阅范围。
    goto :END
)
if /i "%PICK%"=="0" (
    echo   已取消订阅变更。
    goto :END
)

set "MODE="
if /i "%PICK%"=="A" (
    set "MODE=FULL"
    set "DRY="
) else if /i "%PICK%"=="C" (
    set "MODE=STEP"
    set "DRY=!DRY!"
) else (
    set "MODE=STEP"
    call :RESOLVE "%PICK%"
    if errorlevel 1 goto :END
)

if "!MODE!"=="STEP" (
    echo.
    if defined DRY (
        echo   订阅模式：保留当前 + 追加指定分组
        echo   将追加：!DRY!
    ) else (
        echo   订阅模式：只保留当前，不做任何增删
    )
) else (
    echo.
    echo   订阅模式：全量（以表格为准，表格没有的将被取消）
)

echo.
echo [2/4] 生成对账报告（只读，不改任何文件）
echo    （请重点看最后的「新增 / 删除 / 保留」以及基准表同步提示）
echo.
if "!MODE!"=="STEP" (
    if defined DRY (
        rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
        call :PYOUT scripts\sync_nodes.py --table "%TABLE%" --keep-current --dry-groups "%DRY%"
    ) else (
        rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
        call :PYOUT scripts\sync_nodes.py --table "%TABLE%" --keep-current
    )
) else (
    rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
    call :PYOUT scripts\sync_nodes.py --table "%TABLE%"
)
if errorlevel 1 (
    echo.
    echo   [失败] 报告生成出错
    goto :END
)

echo.
echo --------------------------------------------
echo [3/4] 是否应用（写出 config\nodes.py）？
echo --------------------------------------------
set "ANS="
set /p "ANS=   确认应用请输入 y，直接回车=只看报告 > "
if /i not "%ANS%"=="y" (
    echo.
    echo   已取消，未修改任何文件。
    goto :END
)

echo.
if "!MODE!"=="STEP" (
    if defined DRY (
        rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
        call :PYOUT scripts\sync_nodes.py --table "%TABLE%" --apply --keep-current --dry-groups "%DRY%"
    ) else (
        rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
        call :PYOUT scripts\sync_nodes.py --table "%TABLE%" --apply --keep-current
    )
) else (
    rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
    call :PYOUT scripts\sync_nodes.py --table "%TABLE%" --apply
)
if errorlevel 1 (
    echo.
    echo   [失败] 写出 nodes.py 出错
    goto :END
)

echo.
echo --------------------------------------------
echo [4/4] 是否立即重启服务让订阅生效？
echo --------------------------------------------
echo   OPCUAScheduler - 分钟报表调度器（先重启，约 8 秒）
echo   OPCUABridge    - OPC UA 订阅服务（后重启，约 15 秒中断）
echo   注意：修改订阅清单后必须重启，否则不会生效。
echo --------------------------------------------
set "GO="
set /p "GO=   确认重启请输入 y，直接回车=稍后手动重启 > "
if /i not "%GO%"=="y" (
    echo.
    echo   已跳过重启。稍后需手动重启两个服务才生效。
    goto :END
)

echo.
echo   [1/2] 重启 OPCUAScheduler ...
net stop OPCUAScheduler >nul 2>&1
net start OPCUAScheduler >nul 2>&1
if errorlevel 1 (
    echo         [失败] 无法启动调度器
    goto :RESTART_FAIL
)
echo         等待 8 秒 ...
timeout /t 8 /nobreak >nul
echo   [2/2] 重启 OPCUABridge ...
net stop OPCUABridge >nul 2>&1
net start OPCUABridge >nul 2>&1
if errorlevel 1 (
    echo         [失败] 无法启动桥接器
    goto :RESTART_FAIL
)
echo         等待 25 秒 ...
timeout /t 25 /nobreak >nul
goto :RESTART_VERIFY

:RESTART_FAIL
echo.
echo   [失败] 重启未成功，请手动执行：
echo       net stop OPCUAScheduler && net start OPCUAScheduler
echo       net stop OPCUABridge && net start OPCUABridge
goto :END

:RESTART_VERIFY
echo.
echo ============================================
echo    重启完成，自动验证中 ...
echo ============================================
echo.
rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
call :PYOUT scripts\verify_after_restart.py
if errorlevel 1 (
    echo.
    echo   [提示] 自动验证未完全通过，请查看上方警告。
)

:END
echo.
pause
endlocal
exit /b 0

rem ---- 解析分组编号 -> 组名（交给 Python，避免 for /f 中文陷阱）----

rem ---- Python 子进程输出转存文件后 type 显示 ----
rem 本机是 Windows UTF-8 模式，Python stdout 输出 utf-8 字节，
rem 而 cmd 按 GBK 解读 -> 中文乱码。写文件 + type 已验证正常。
:PYOUT
set "_plog=%TEMP%\opcua_py_out.txt"
del /q "%_plog%" >nul 2>&1
rem gbk_wrap 把Python 的 utf-8 输出转成 GBK 字节，chcp 936 下 type 才能正确显示
"%PY%" scripts\gbk_wrap.py %* > "%_plog%" 2>&1
set "_prc=%errorlevel%"
if exist "%_plog%" type "%_plog%"
del /q "%_plog%" >nul 2>&1
exit /b %_prc%

:RESOLVE
set "RES=%TEMP%\opcua_sync_res.txt"
"%PY%" scripts\pick_groups.py "%TABLE%" "%~1" > "%RES%" 2>&1
if errorlevel 1 (
    echo.
    type "%RES%"
    del /q "%RES%" >nul 2>&1
    exit /b 1
)
set "DRY="
for /f "usebackq delims=" %%v in ("%RES%") do set "DRY=%%v"
del /q "%RES%" >nul 2>&1
exit /b 0