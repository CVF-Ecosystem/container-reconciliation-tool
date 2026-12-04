@echo off
setlocal
pushd "%~dp0" || exit /b 1
python -m PyInstaller --version >nul 2>&1
if errorlevel 1 (
    python -m pip install "pyinstaller>=6,<7"
    if errorlevel 1 goto failed
)
python -m PyInstaller --noconfirm --clean app_gui.spec
if errorlevel 1 goto failed
if not exist "dist\ContainerReconciliation_V5.7.exe" goto failed
echo Built "%CD%\dist\ContainerReconciliation_V5.7.exe"
popd
exit /b 0

:failed
echo Build failed. 1>&2
popd
exit /b 1
