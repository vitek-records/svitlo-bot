@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo Передаю адреси з addresses.ini у закрите сховище GitHub...
gh secret set ADDRESSES < addresses.ini
if errorlevel 1 (
  echo.
  echo НЕ ВДАЛОСЯ. Перевірте інтернет і вхід у GitHub: gh auth status
) else (
  echo.
  echo Готово. Хмара візьме нові адреси з наступної перевірки ^(до 5-15 хв^).
)
echo.
pause
