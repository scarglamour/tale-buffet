@echo off
rem Start Tale Buffet and open it in its own window.
rem Close this window (or press Ctrl+C) to stop the app.
rem Extra options are passed on, e.g.:  start.bat --fresh   or   start.bat --port 8001
rem
rem The page opens in a separate Firefox profile (%LOCALAPPDATA%\Tale Buffet\firefox-profile)
rem with its own taskbar button, independent of your main Firefox: closing one
rem leaves the other running. Without Firefox: an Edge app window with its own
rem profile; without either: the default browser.
rem To choose, set BROWSER below to firefox, edge or default.

setlocal
cd /d "%~dp0"

set "BROWSER=firefox"
set "DATA_DIR=%LOCALAPPDATA%\Tale Buffet"

set "FIREFOX=%ProgramFiles%\Mozilla Firefox\firefox.exe"
if not exist "%FIREFOX%" set "FIREFOX=%ProgramFiles(x86)%\Mozilla Firefox\firefox.exe"
if not exist "%FIREFOX%" set "FIREFOX=%LOCALAPPDATA%\Mozilla Firefox\firefox.exe"
set "EDGE=%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE%" set "EDGE=%ProgramFiles%\Microsoft\Edge\Application\msedge.exe"

rem Internal: "start.bat --open-only PORT" only opens the page (used below).
if /i "%~1"=="--open-only" (
  set "URL=http://127.0.0.1:%~2/"
  call :open
  exit /b 0
)

title Tale Buffet

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Cannot find %PY%.
  echo Create the environment first:  python -m venv .venv  then  .venv\Scripts\pip install -e .
  pause
  exit /b 1
)

rem The port: 8000 unless --port N is given.
set "PORT=8000"
set "NEXT="
for %%A in (%*) do (
  if defined NEXT (set "PORT=%%~A" & set "NEXT=")
  if /i "%%~A"=="--port" set "NEXT=1"
)
set "URL=http://127.0.0.1:%PORT%/"

rem Already running? Then just open the page.
netstat -ano -p tcp | findstr /r /c:"127\.0\.0\.1:%PORT% .*LISTENING" >nul
if not errorlevel 1 (
  echo Tale Buffet is already running on %URL%
  call :open
  exit /b 0
)

rem Open the page once the server has had a moment to start.
start "" /b cmd /c "ping -n 3 127.0.0.1 >nul & call "%~f0" --open-only %PORT%"

"%PY%" -m tale_buffet --no-browser %*
if errorlevel 1 (
  echo.
  echo Tale Buffet stopped with an error ^(see above^).
  pause
)
exit /b

:open
if /i "%BROWSER%"=="firefox" if exist "%FIREFOX%" goto open_firefox
if /i not "%BROWSER%"=="default" if exist "%EDGE%" goto open_edge
start "" "%URL%"
exit /b 0

:open_firefox
rem Firefox sends the page to this profile's window if it is already open.
rem user.js is rewritten each time: its own taskbar group (the Microsoft Store
rem Firefox ignores this), no first-run and default-browser pages.
set "FFPROFILE=%DATA_DIR%\firefox-profile"
if not exist "%FFPROFILE%" mkdir "%FFPROFILE%"
> "%FFPROFILE%\user.js" (
  echo user_pref("taskbar.grouping.useprofile", true^);
  echo user_pref("browser.shell.checkDefaultBrowser", false^);
  echo user_pref("browser.aboutwelcome.enabled", false^);
  echo user_pref("datareporting.policy.dataSubmissionPolicyBypassNotification", true^);
  echo user_pref("browser.startup.homepage_override.mstone", "ignore"^);
  echo user_pref("startup.homepage_welcome_url", ""^);
  echo user_pref("startup.homepage_first_run_url", ""^);
)
start "" "%FIREFOX%" --profile "%FFPROFILE%" "%URL%"
exit /b 0

:open_edge
start "" "%EDGE%" --user-data-dir="%DATA_DIR%\edge-profile" --no-first-run --no-default-browser-check --app="%URL%"
exit /b 0
