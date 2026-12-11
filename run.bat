@echo off
rem lol_cd_tool.py をダブルクリックで起動する（exe を使わずに Python 版で動かす）
rem 引数はそのまま渡す（例: run.bat --mock sample_allgamedata.json）
chcp 65001 > nul
cd /d "%~dp0"

rem pythonw なら黒いコンソール窓を出さずに起動して、この窓はすぐ閉じる
where pythonw > nul 2>&1
if %errorlevel%==0 (
    start "" pythonw lol_cd_tool.py %*
    exit /b
)

rem pythonw が無ければ python で起動（エラーが出たら読めるように止める）
where python > nul 2>&1
if %errorlevel%==0 (
    python lol_cd_tool.py %*
    if errorlevel 1 pause
    exit /b
)

echo Python が見つかりません。Python をインストールして PATH を通してください。
pause
