@echo off
cd /d "%~dp0"
echo CRAiG — Claude RAG Intelligence Graph
echo Avvio su http://127.0.0.1:7272
echo.
py -m uvicorn app:app --host 127.0.0.1 --port 7272 --reload
pause
