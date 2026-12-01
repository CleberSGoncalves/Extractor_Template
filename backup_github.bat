@echo off
cd /d "%~dp0"
git add .
git commit -m "chore: sincronizacao de versao Extractor Template" 2>nul
git push -u origin main
pause
