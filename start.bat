@echo off
rem LLM Wiki headless service: serves the WebUI on http://127.0.0.1:19828 and
rem opens the default browser. The console stays minimized but visible so bind
rem errors and port conflicts are readable.
rem
rem Builds the WebUI first so a fresh checkout works on first launch. Set
rem LLM_WIKI_SKIP_BUILD=1 to reuse an existing dist\ build. Set
rem LLM_WIKI_USE_PREBUILT=1 to prefer an already-packaged exe for the server.
setlocal
cd /d "%~dp0"

call :build_webui
if errorlevel 1 exit /b 1

if "%LLM_WIKI_USE_PREBUILT%"=="1" (
  if exist "bin\llm-wiki-server.exe" (
    start "" /min "bin\llm-wiki-server.exe" %*
    exit /b 0
  )
  if exist "target\release\llm-wiki-server.exe" (
    start "" /min "target\release\llm-wiki-server.exe" %*
    exit /b 0
  )
)

where uv >nul 2>nul
if %ERRORLEVEL%==0 (
  start "" /min cmd /c "uv run --no-dev python -m llm_wiki_server %*"
  exit /b 0
)

if exist "bin\llm-wiki-server.exe" (
  start "" /min "bin\llm-wiki-server.exe" %*
  exit /b 0
)
if exist "target\release\llm-wiki-server.exe" (
  start "" /min "target\release\llm-wiki-server.exe" %*
  exit /b 0
)

echo Neither uv nor llm-wiki-server.exe was found.
echo Install uv ^(https://docs.astral.sh/uv/^) and run:  uv sync
pause
exit /b 1

:build_webui
if "%LLM_WIKI_SKIP_BUILD%"=="1" (
  if not exist "dist\index.html" (
    echo LLM_WIKI_SKIP_BUILD=1 but dist\index.html is missing. 1>&2
    exit /b 1
  )
  exit /b 0
)

where npm >nul 2>nul
if errorlevel 1 (
  if exist "dist\index.html" (
    echo npm not found; using existing dist\ build. 1>&2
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
call npm run build
if errorlevel 1 (
  echo WebUI build failed. Aborting startup. 1>&2
  exit /b 1
)
exit /b 0
