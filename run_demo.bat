@echo off
setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0" || exit /b 1

if exist ".venv\Scripts\python.exe" (
  ".venv\Scripts\python.exe" -c "import sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,13) else 1)" >nul 2>nul
  if errorlevel 1 (
    echo Existing .venv is not compatible with Python 3.11-3.12. Recreating it.
    rmdir /s /q ".venv" || exit /b 1
  )
)

if not exist ".venv\Scripts\python.exe" (
  set "PYTHON_EXE="
  set "PYTHON_ARGS="

  where py >nul 2>nul
  if not errorlevel 1 (
    for %%V in (3.12 3.11) do (
      if not defined PYTHON_EXE (
        py -%%V -c "import sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,13) else 1)" >nul 2>nul
        if not errorlevel 1 (
          set "PYTHON_EXE=py"
          set "PYTHON_ARGS=-%%V"
        )
      )
    )
  )

  if not defined PYTHON_EXE (
    where python >nul 2>nul
    if not errorlevel 1 (
      python -c "import sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,13) else 1)" >nul 2>nul
      if not errorlevel 1 set "PYTHON_EXE=python"
    )
  )

  if not defined PYTHON_EXE (
    echo Python 3.11 or 3.12 was not found. Install a supported version and retry.
    exit /b 1
  )

  !PYTHON_EXE! !PYTHON_ARGS! -m venv .venv || exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
  echo Failed to create .venv with Python 3.11+.
  exit /b 1
)
call ".venv\Scripts\activate.bat" || exit /b 1
python -c "import sys; raise SystemExit(0 if (3,11) <= sys.version_info[:2] < (3,13) else 1)" || (
  echo Python 3.11-3.12 is required.
  exit /b 1
)
python -m pip install --only-binary=:all: --require-hashes -r requirements.txt --disable-pip-version-check --progress-bar off || exit /b 1
set "KB_DB_PATH=%CD%\demo_kb.db"
python tools\build_sample_db.py --output "%KB_DB_PATH%" || exit /b 1
python -m uvicorn app.main:app --host 127.0.0.1 --port 8000
