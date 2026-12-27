@echo off
chcp 65001 >nul
title Video Downloader - محمل الفيديوهات

echo.
echo   ==========================================
echo     محمل الفيديوهات المباشر إلى الحاسوب
echo     YouTube, Instagram, Facebook, TikTok...
echo   ==========================================
echo.

where python >nul 2>nul
if %errorlevel% neq 0 (
    echo [خطأ] Python غير مثبت. يرجى تثبيته من https://www.python.org/downloads/
    pause
    exit /b 1
)

python -c "import yt_dlp" >nul 2>nul
if %errorlevel% neq 0 (
    echo [1/2] جاري تثبيت مكتبة yt-dlp لأول مرة...
    python -m pip install -r requirements.txt --upgrade
    if %errorlevel% neq 0 (
        echo [خطأ] فشل تثبيت yt-dlp. تأكد من اتصالك بالإنترنت.
        pause
        exit /b 1
    )
)

echo [2/2] جاري تشغيل الموقع وفتحه في المتصفح...
start "" http://127.0.0.1:8765
python server.py
pause
