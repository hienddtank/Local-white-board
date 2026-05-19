@echo off
setlocal EnableExtensions EnableDelayedExpansion

cd /d "%~dp0"

set "APP_NAME=LocalWhiteboard"
set "ENTRY_FILE=local_whiteboard_app.py"
set "PYTHON_EXE="

if exist ".venv\Scripts\python.exe" set "PYTHON_EXE=.venv\Scripts\python.exe"
if not defined PYTHON_EXE if exist "venv\Scripts\python.exe" set "PYTHON_EXE=venv\Scripts\python.exe"
if not defined PYTHON_EXE set "PYTHON_EXE=python"

echo [1/5] Using Python: %PYTHON_EXE%
%PYTHON_EXE% --version >nul 2>&1
if errorlevel 1 (
  echo Python was not found. Activate your venv or install Python first.
  exit /b 1
)

if not exist "%ENTRY_FILE%" (
  echo Missing entry file: %ENTRY_FILE%
  exit /b 1
)

echo [2/5] Checking PyInstaller
%PYTHON_EXE% -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
  echo PyInstaller not found. Installing it into the active Python environment...
  %PYTHON_EXE% -m pip install pyinstaller
  if errorlevel 1 (
    echo Failed to install PyInstaller.
    exit /b 1
  )
)

echo [3/5] Cleaning previous build output
if exist "build" rmdir /s /q "build"
if exist "dist" rmdir /s /q "dist"

echo [4/5] Building %APP_NAME%
%PYTHON_EXE% -m PyInstaller ^
  --noconfirm ^
  --clean ^
  --onefile ^
  --console ^
  --name "%APP_NAME%" ^
  --runtime-tmpdir ".\_pyi_runtime" ^
  --collect-all fastapi ^
  --collect-all starlette ^
  --collect-all uvicorn ^
  --collect-all pydantic ^
  --collect-all pydantic_core ^
  --collect-all anyio ^
  --collect-submodules fastapi ^
  --collect-submodules starlette ^
  --collect-submodules uvicorn ^
  --collect-submodules anyio ^
  --collect-submodules pydantic ^
  --collect-submodules pydantic_core ^
  --collect-submodules multipart ^
  --collect-submodules click ^
  --collect-submodules h11 ^
  --collect-submodules websockets ^
  --collect-submodules httptools ^
  --collect-submodules sniffio ^
  "%ENTRY_FILE%"

if errorlevel 1 (
  echo Build failed.
  exit /b 1
)

echo [5/5] Build completed
echo Output: dist\%APP_NAME%.exe
exit /b 0
