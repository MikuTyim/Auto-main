@echo off
rem ===========================================================================
rem Auto-main webui launcher (double-click this file)
rem
rem Starts tools\webui_control_server.py in THIS console window and asks the
rem backend to open the control page (--open).
rem
rem The port is NOT chosen here: the backend binds its own port (default from
rem its --port option) and opens exactly the URL it bound, so the two can never
rem drift apart. Pass --port yourself if the default port is taken, e.g.
rem     start_webui.bat --port 24911
rem
rem Closing this console is NOT a reliable way to stop the bot: the backend can
rem only forward a stop signal and wait a few seconds. Stop the bot with the
rem "Stop" button on the page or F12 inside the game, and check the log says the
rem keys were released.
rem
rem This file is pure ASCII on purpose: a GBK / cp437 console would print raw
rem Chinese bytes as garbage. The Chinese hints below are printed through Python
rem instead, which encodes them to the real console codepage.
rem ===========================================================================
setlocal
pushd "%~dp0"

set "ENTRY=tools\webui_control_server.py"
set "RC=0"
set "PYEXE="
set "PYARG="

rem -- 1) project venv first: the dependencies were installed into it ----------
if exist ".venv\Scripts\python.exe" set "PYEXE=.venv\Scripts\python.exe"
if not defined PYEXE if exist "venv\Scripts\python.exe" set "PYEXE=venv\Scripts\python.exe"
if defined PYEXE goto :check_entry

rem -- 2) the 'py -3' launcher, tested for real (it may exist but be broken) ---
py -3 -c "import sys" >nul 2>nul
if not errorlevel 1 (
    set "PYEXE=py"
    set "PYARG=-3"
    goto :check_entry
)

rem -- 3) plain 'python' on PATH; the Store stub fails this import test --------
python -c "import sys" >nul 2>nul
if not errorlevel 1 (
    set "PYEXE=python"
    goto :check_entry
)

echo [ERROR] No usable Python 3 interpreter found.
echo         Install Python 3.12 with "Add python.exe to PATH", or create .venv
echo         in this folder (python -m venv .venv).
pause
set "RC=3"
goto :end

:check_entry
if not exist "%ENTRY%" goto :missing_entry

echo [INFO] Starting the Auto-main webui control backend...
echo [INFO] Closing this console does NOT reliably stop the bot.
echo [INFO] Use the "Stop" button on the page, or F12 inside the game.
echo.
"%PYEXE%" %PYARG% "%ENTRY%" --open %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" goto :run_failed
goto :end

:run_failed
echo.
echo [ERROR] The control backend exited with code %RC%.
echo         Read the message above: when the port is already used, rerun with
echo         a free port, for example:  start_webui.bat --port 24911
pause
goto :end

:missing_entry
echo [ERROR] %ENTRY% is missing - this repository looks incomplete.
call :zh "\u627e\u4e0d\u5230 tools/webui_control_server.py\uff0c\u8bf7\u5148\u6062\u590d\u4ed3\u5e93\u6587\u4ef6\uff0c\u518d\u91cd\u65b0\u53cc\u51fb start_webui.bat\u3002"
pause
set "RC=2"
goto :end

:end
popd
endlocal & exit /b %RC%

:zh
rem Print a \uXXXX escaped Chinese line through Python, so this .bat stays ASCII.
"%PYEXE%" %PYARG% -c "import codecs,sys;t=codecs.decode(sys.argv[1],'unicode_escape');sys.stdout.buffer.write(t.encode(sys.stdout.encoding or 'utf-8','replace')+b'\n')" %1
goto :eof
