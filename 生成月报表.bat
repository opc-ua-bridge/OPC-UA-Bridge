@echo off
chcp 936>nul
setlocal EnableDelayedExpansion
title OPC UA Monthly Report

set "BRIDGE=C:\Users\Administrator\WorkBuddy\2026-05-21-10-09-10\OPC-UA-Bridge\opcua_api_bridge"
set "PY=D:\opcua_venv\Scripts\python.exe"
set "OUTDIR=%BRIDGE%\reporter\output\monthly"

cd /d "%BRIDGE%"

set "DEF_Y=%date:~0,4%"
call :defmonth
set "COUNT=0"
set "MODE=LOOP"

rem ---------- 命令行参数模式：生成月报表.bat 9 | 5 6 7 | 2026-05 2026-06 | 5..9 ----------
if not "%~1"=="" (
    set "MODE=ARG"
    set "ARG=%*"
    set "VER=%~2"
    if "%VER%"=="" set "VER=1"
    goto :PROCESS
)

:LOOP
echo.
echo ============================================
echo    OPC UA 月报表生成器    （当前年：%DEF_Y%）
echo ============================================
echo    数据可用范围：2026-05 起（history.db 最早 2026-05-21）
echo    输出目录：%OUTDIR%
echo --------------------------------------------
echo    输入示例：
echo        9              生成 %DEF_Y%-09（按下面所选版本）
echo        5 6 7          连续生成 5、6、7 月
echo        5..9           连续生成 5 到 9 月
echo        2026-05        指定年份（跨年后补历史月必须用完整格式）
echo        2026-05 2026-06
echo --------------------------------------------
echo    输入 q 或直接回车 = 退出
echo --------------------------------------------
set "IN="
set /p "IN=请选择月份 > "
if /i "%IN%"=="q" goto :END
if not defined IN (
    echo.
    echo   未输入月份，退出。
    goto :END
)
set "ARG=%IN%"

rem ---------- 选择报表版本 ----------
echo.
echo --------------------------------------------
echo    报表版本：
echo        1. 分组版（每工序一个 sheet：磺化/酸化/中和碱熔）★ 推荐
echo        2. 单表版（所有列一张表，与旧版一致）
echo        3. 两种都生成
echo        0. 跳过月报表
echo --------------------------------------------
set "VER="
set /p "VER=请选择版本 > "
if /i "%VER%"=="0" goto :END
if "%VER%"=="" set "VER=1"

:PROCESS
for %%T in (%ARG%) do call :ONE %%T
if "%MODE%"=="ARG" goto :END
goto :LOOP

rem ================= 处理单个 token =================
:ONE
set "TK=%~1"
echo %TK%| findstr /c:".." >nul
if not errorlevel 1 goto :RANGE
set "YY="
set "MO="
echo %TK%| findstr /c:"-" >nul
if not errorlevel 1 goto :SPLIT
echo %TK%| findstr /c:"/" >nul
if not errorlevel 1 goto :SPLIT
set "YY=%DEF_Y%"
set "MO=%TK%"
goto :CHECK

:SPLIT
for /f "tokens=1,2 delims=-/" %%a in ("%TK%") do (set "YY=%%a"& set "MO=%%b")
goto :CHECK

:CHECK
echo %YY%| findstr /r "^[0-9][0-9][0-9][0-9]$" >nul
if errorlevel 1 (
    echo.
    echo   [错误] 年份无效：%YY%     正确格式：2026 或 2026-09
    goto :eof
)
echo %MO%| findstr /r "^[0-9][0-9]*$" >nul
if errorlevel 1 (
    echo.
    echo   [错误] 月份无效：%MO%     请输入 1-12
    goto :eof
)
if "%MO:~0,1%"=="0" set "MO=%MO:~1%"
if "%MO%"=="" set "MO=0"
if %MO% LSS 1 goto :BADMONTH
if %MO% GTR 12 goto :BADMONTH
call :pad2 MO
goto :GEN

:BADMONTH
echo.
echo   [错误] 月份超出范围：%MO%     请输入 1-12
goto :eof

rem ================= 范围：5..9  或  2026-05..2026-09  或  2026-05..09 =================
:RANGE
for /f "tokens=1,2 delims=." %%a in ("%TK%") do (set "RA=%%a"& set "RB=%%b")
call :splyt "%RA%" RYA RMA
call :splyt "%RB%" RYB RMB
if not "%RYB%"=="%RYA%" (
    echo.
    echo   [错误] 范围不支持跨年：%TK%     请分开输入，例如：2026-12 2027-01
    goto :eof
)
call :chkmon RMA
if errorlevel 1 (
    echo.
    echo   [错误] 范围起点月份无效：%RMA%
    goto :eof
)
call :chkmon RMB
if errorlevel 1 (
    echo.
    echo   [错误] 范围终点月份无效：%RMB%
    goto :eof
)
if %RMA% GTR %RMB% (
    echo.
    echo   [错误] 范围起点大于终点：%TK%
    goto :eof
)
set /a "RI=%RMA%"
:RLOOP
if %RI% GTR %RMB% goto :eof
set "YY=%RYA%"
set "MO=%RI%"
call :pad2 MO
call :GEN
set /a "RI+=1"
goto :RLOOP

rem ================= 执行生成 =================
:GEN
if "%VER%"=="1" (
    call :DO_GEN 2
    goto :eof
)
if "%VER%"=="2" (
    call :DO_GEN 1
    goto :eof
)
call :DO_GEN 2
call :DO_GEN 1
goto :eof

rem ---- :DO_GEN <suffix>  suffix: 2=分组版  1=单表版 3=两者 ----
:DO_GEN
set "_sfx="
if "%~1"=="2" (
    set "_sfx=_分组版"
) else if "%~1"=="1" (
    set "_sfx="
)
set "_fn=opcua_monthly_%YY%-%MO%%_sfx%.xlsx"

echo.
echo --------------------------------------------
echo    正在生成：%YY%-%MO%[%_sfx%]   请稍候（整月约 1-2 分钟）...
echo --------------------------------------------
if "%~1"=="2" (
    rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
    call :PYOUT reporter\monthly_report_v2.py --month %YY%-%MO%
) else (
    rem 转存文件再 type 显示，避免 Windows UTF-8 模式中文乱码
    call :PYOUT reporter\monthly_report.py --month %YY%-%MO%
)
if errorlevel 1 (
    echo.
    echo   [失败] %YY%-%MO%%_sfx% 生成出错
) else (
    if exist "%OUTDIR%\%_fn%" (
        echo.
        echo   [完成] %YY%-%MO%%_sfx%   ^>^> %_fn%
        set /a COUNT+=1
    ) else (
        echo.
        echo   [无数据] %YY%-%MO%%_sfx% 在历史库中无记录，未生成文件
    )
)
goto :eof

rem ================= 收尾 =================
:END
echo.
if %COUNT% GTR 0 (
    echo   本轮共生成 %COUNT% 个月份报表，正在打开输出目录...
    start "" explorer "%OUTDIR%"
) else (
    echo   未生成任何报表，退出。
)
echo.
pause
endlocal
goto :eof

rem ================= 子过程 =================
:defmonth
set "DEF_M=%date:~5,2%"
set "DEF_M=%DEF_M:/=%"
set "DEF_M=%DEF_M:-=%"
set "DEF_M=%DEF_M: =%"
if "%DEF_M:~0,1%"=="0" set "DEF_M=%DEF_M:~1%"
if "%DEF_M%"=="" set "DEF_M=1"
if %DEF_M% LSS 10 set "DEF_M=0%DEF_M%"
goto :eof

:pad2
set "_v=!%1!"
set "_v=%_v:/=%"
set "_v=%_v:-=%"
set "_v=%_v: =%"
if "%_v:~0,1%"=="0" set "_v=%_v:~1%"
if "%_v%"=="" set "_v=1"
if %_v% LSS 10 set "_v=0%_v%"
set "%1=%_v%"
goto :eof

:splyt
set "_s=%~1"
set "_s=%_s:/=%"
echo %_s%| findstr /c:"-" >nul
if not errorlevel 1 (
    for /f "tokens=1,2 delims=-" %%a in ("%_s%") do (set "%2=%%a"& set "%3=%%b")
) else (
    set "%2=%DEF_Y%"
    set "%3=%_s%"
)
goto :eof

:chkmon
set "_m=!%1!"
set "_m=%_m:/=%"
set "_m=%_m:-=%"
set "_m=%_m: =%"
if "%_m:~0,1%"=="0" set "_m=%_m:~1%"
if "%_m%"=="" set "_m=0"
echo %_m%| findstr /r "^[0-9][0-9]*$" >nul
if errorlevel 1 exit /b 1
if %_m% LSS 1 exit /b 1
if %_m% GTR 12 exit /b 1
if "%_m:~0,1%"=="0" set "_m=%_m:~1%"
if %_m% LSS 10 set "_m=0%_m%"
set "%1=%_m%"
exit /b 0


rem ---- Python 子进程输出转 GBK 后写文件，再 type 显示 ----
rem 本机是 Windows UTF-8 模式，Python stdout 为 utf-8 字节，
rem chcp 936 下的type 不会做编码转换 -> 必须先转成 GBK 字节。
:PYOUT
set "_plog=%TEMP%\opcua_py_out.txt"
del /q "%_plog%" >nul 2>&1
"%PY%" scripts\gbk_wrap.py %* > "%_plog%" 2>&1
set "_prc=%errorlevel%"
if exist "%_plog%" type "%_plog%"
del /q "%_plog%" >nul 2>&1
exit /b %_prc%
