@echo off
rem ============================================================
rem  DGXBridge installer — After Effects ScriptUI Panels へコピー
rem  ★ドッキング可能にするには ScriptUI Panels 配置が必須★
rem  (ファイル>スクリプト>実行 だとフローティング固定になる)
rem  使い方: このbatを右クリック→「管理者として実行」
rem  インストール後: AEを再起動 → ウィンドウメニュー最下部の
rem  「DGXBridge.jsx」→ 出てきたパネルをタブへドラッグでドッキング
rem ============================================================
setlocal enabledelayedexpansion
chcp 65001 >nul

set "JSX=%~dp0DGXBridge.jsx"
if not exist "%JSX%" (
    echo [エラー] DGXBridge.jsx が見つかりません: %JSX%
    pause
    exit /b 1
)

set FOUND=0
for /d %%D in ("C:\Program Files\Adobe\Adobe After Effects*") do (
    set "DEST=%%D\Support Files\Scripts\ScriptUI Panels"
    if exist "%%D\Support Files\Scripts" (
        if not exist "!DEST!" mkdir "!DEST!"
        copy /Y "%JSX%" "!DEST!\" >nul
        if errorlevel 1 (
            echo [失敗] !DEST! へコピーできません。管理者として実行してください
        ) else (
            echo [OK] !DEST!
            set FOUND=1
        )
    )
)

if !FOUND!==0 (
    echo [エラー] After Effects が見つからないか、コピーに失敗しました
) else (
    echo.
    echo 完了。AEを再起動し「ウィンドウ」メニューから DGXBridge.jsx を開いてください
)
pause
