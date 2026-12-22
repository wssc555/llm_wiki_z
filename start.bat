@echo off
rem LLM Wiki headless service: serves the WebUI on http://127.0.0.1:19828 and
rem opens the default browser. Runs in the foreground in this console so
rem Ctrl+C stops the service cleanly; bind errors and port conflicts stay visible.
rem On startup failure the window pauses so the error can be read.
rem
rem Builds the WebUI first so a fresh checkout works on first launch. Set
rem LLM_WIKI_SKIP_BUILD=1 to reuse an existing dist\ build. Set
rem LLM_WIKI_USE_PREBUILT=1 to prefer an already-packaged exe for the server.
setlocal
cd /d "%~dp0"

call :build_webui
if errorlevel 1 goto :fail

if "%LLM_WIKI_USE_PREBUILT%"=="1" (
  if exist "bin\llm-wiki-server.exe" goto :run_prebuilt_bin
  if exist "target\release\llm-wiki-server.exe" goto :run_prebuilt_target
)

where uv >nul 2>nul
if not errorlevel 1 goto :run_uv

if exist "bin\llm-wiki-server.exe" goto :run_prebuilt_bin
if exist "target\release\llm-wiki-server.exe" goto :run_prebuilt_target

echo Neither uv nor llm-wiki-server.exe was found.
goto :fail

rem Keep the server in the foreground: Ctrl+C must reach uv/python/exe.
:run_uv
uv run --no-dev python -m llm_wiki_server %*
goto :check_exit

:run_prebuilt_bin
"bin\llm-wiki-server.exe" %*
goto :check_exit

:run_prebuilt_target
"target\release\llm-wiki-server.exe" %*
goto :check_exit

:check_exit
if not errorlevel 1 exit /b 0
set "LLM_WIKI_EXIT_CODE=%ERRORLEVEL%"
echo.
echo LLM Wiki exited with error %LLM_WIKI_EXIT_CODE%.
goto :fail_pause

:fail
set "LLM_WIKI_EXIT_CODE=1"

:fail_pause
echo.
echo Startup failed. See the error above.
echo Press any key to close this window.
pause >nul
exit /b %LLM_WIKI_EXIT_CODE%

:build_webui
if "%LLM_WIKI_SKIP_BUILD%"=="1" (
  if not exist "dist\index.html" (
    echo LLM_WIKI_SKIP_BUILD=1 but dist\index.html is missing. 1>&2
    exit /b 1
  )
  if not exist "dist-worker\index.mjs" (
    echo Warning: background ingest worker is missing. Run npm run build:worker. 1>&2
  )
  exit /b 0
)

where npm >nul 2>nul
if errorlevel 1 (
  if exist "dist\index.html" (
    echo npm not found; using existing dist\ build. 1>&2
    if not exist "dist-worker\index.mjs" echo Warning: background ingest worker is missing; ingest will remain queued. 1>&2
    exit /b 0
  )
  echo npm not found and dist\ is missing. Install Node.js 20+. 1>&2
  exit /b 1
)

if not exist "node_modules" (
  echo Installing frontend dependencies...
  if exist "package-lock.json" (
    call npm ci
  ) else (
    call npm install
  )
  if errorlevel 1 exit /b 1
)

echo Building WebUI...
call npm run build:no-typecheck
if errorlevel 1 (
  echo WebUI build failed. Aborting startup. 1>&2
  exit /b 1
)
exit /b 0
