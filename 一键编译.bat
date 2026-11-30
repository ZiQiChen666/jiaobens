@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ==========================================
echo  一键编译  CreatureCuriosKeyer
echo  （增量编译；要全量重编：给本命令加 --clean）
echo ==========================================
echo.
python build_oneclick.py %*
set RC=%ERRORLEVEL%
echo.
if not "%RC%"=="0" echo [失败] 返回码 %RC%
pause
exit /b %RC%
