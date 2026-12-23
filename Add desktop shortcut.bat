@echo off
rem Site Publisher 1.10 - puts a Site Publisher shortcut on the desktop
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\Site Publisher.lnk');$s.TargetPath='%~dp0Site Publisher.bat';$s.WorkingDirectory='%~dp0';$s.IconLocation=$env:SystemRoot+'\System32\shell32.dll,13';$s.WindowStyle=7;$s.Save()"
echo.
echo   A "Site Publisher" shortcut is now on your desktop.
echo   Keep this folder where it is: the shortcut points here.
echo.
pause
