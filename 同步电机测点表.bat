@echo off
chcp 936>nul
title 同步电机测点表
setlocal EnableDelayedExpansion

set "BRIDGE=C:\Users\Administrator\WorkBuddy\2026-05-21-10-09-10\OPC-UA-Bridge\opcua_api_bridge"
set "PY=D:\opcua_venv\Scripts\python.exe"

cd /d "%BRIDGE%"

:MENU
echo.
echo  ============================================================
echo     电机测点表同步工具   改完 config\电机测点表.xlsx 后用这个
echo  ============================================================
echo.
echo   表格来源：config\电机测点表.xlsx
echo   目标配置：config\motors.json
echo.
echo   请选择要执行的操作：
echo.
echo     1  预览差异（只显示会改什么，不写任何文件，建议先选这个）
echo     2  正式同步（按表格重写 motors.json）
echo         ※ 若表格有新位号，会提醒你自行加进点位清单并做看板点位同步
echo     0  退出
echo.
echo  ------------------------------------------------------------
set "SEL="
set /p "SEL=  请输入序号后回车 > "
if "%SEL%"=="0" goto :END
if "%SEL%"=="1" goto :PREVIEW
if "%SEL%"=="2" goto :APPLY
echo.
echo   [提示] 输入无效，请输入 0 / 1 / 2。
goto :MENU

:PREVIEW
echo.
echo  ---------- 正在预览差异（不会修改文件） ----------
call :RUN scripts\import_motor_table.py --dry-run
goto :AFTER

:APPLY
echo.
echo  ---------- 正在按表格同步 ----------
call :RUN scripts\import_motor_table.py --check-points
goto :AFTER

:AFTER
echo.
echo  ------------------------------------------------------------
if exist "%TEMP%\motor_sync_out.txt" (
  findstr /c:"[HAS_NEW_POINTS]" "%TEMP%\motor_sync_out.txt" >nul 2>&1
  if not errorlevel 1 (
    echo.
    echo   ********************************************************
    echo   *  注意：表格里有新位号还没登记到点位清单.xlsx             *
    echo   *  脚本不会自动加，请手动加进点位清单，                    *
    echo   *  然后去前端看板点一次「点位同步」，                       *
    echo   *  否则新测点不会采集、周报也看不到数值！                   *
    echo   ********************************************************
  )
)
echo.
echo   执行结束。可打开 config\motors.json 或刷新看板确认结果。
echo  ------------------------------------------------------------
echo.
if exist "%TEMP%\motor_sync_out.txt" del /q "%TEMP%\motor_sync_out.txt" >nul 2>&1
pause
goto :MENU

:RUN
set "_plog=%TEMP%\motor_sync_out.txt"
del /q "%_plog%" >nul 2>&1
"%PY%" scripts\gbk_wrap.py %* > "%_plog%" 2>&1
set "_rc=%errorlevel%"
if exist "%_plog%" type "%_plog%"
if not "%_rc%"=="0" (
  echo.
  echo   [失败] 脚本返回错误码 %_rc%，请把上面信息发给维护人员。
)
exit /b %_rc%

:END
endlocal
exit /b 0
