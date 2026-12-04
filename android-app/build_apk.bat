@echo off
setlocal
set "JAVA_HOME=C:\Program Files\Android\Android Studio\jbr"
set "ANDROID_HOME=%LOCALAPPDATA%\Android\Sdk"
set "GRADLE_BIN=%USERPROFILE%\.gradle\wrapper\dists\gradle-9.6.1-bin\4ticwg1pgcbps2hj28r8so764\gradle-9.6.1\bin\gradle.bat"
cd /d "%~dp0"
call "%GRADLE_BIN%" :app:assembleRelease
if %errorlevel% neq 0 exit /b %errorlevel%
if not exist "..\dist" mkdir "..\dist"
copy /Y "app\build\outputs\apk\release\app-release.apk" "..\dist\ViralShortsDashboard.apk"
echo Built ..\dist\ViralShortsDashboard.apk successfully!
