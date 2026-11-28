@echo off
rem ===========================================================================
rem  CrayonJapan Auto-Maker - one-click run
rem
rem  Double-click this file in Explorer: it pulls the newest code, then runs
rem  one publishing slot (run_local.bat --local-once). The window stays open
rem  so the result can be read. No commands to type.
rem
rem  Failure-proof on purpose: a pull that fails (no network, a conflict)
rem  only prints a warning and the run continues with the code on this PC.
rem  A run that fails prints where the log is and still waits at the end.
rem ===========================================================================
setlocal EnableExtensions
cd /d "%~dp0"

echo [1/2] Updating the code (git pull origin main)...
git pull origin main
if errorlevel 1 (
  echo [WARN] git pull failed - continuing with the code on this PC.
  echo        Fix the network or the conflict later; nothing is lost.
)

echo.
echo [2/2] Running one publishing slot...
call run_local.bat --local-once
if errorlevel 1 (
  echo.
  echo [FAIL] The run did not finish cleanly.
  echo        The full log is in the base folder's logs directory
  echo        (run_YYYY-MM-DD.log) - run_local.bat prints its path above.
)

echo.
echo Done. The window stays open - close it when you are ready.
pause
