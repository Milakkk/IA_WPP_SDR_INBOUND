@echo off
echo ================================================================================
echo INICIANDO IRIS (SERVIDOR AI) E WHATSAPP BOT
echo ================================================================================
echo.

REM Iniciar servidor AI em nova janela
echo [1/2] Iniciando servidor AI na porta 8000...
start "Iris AI Server" cmd /k "cd /d %~dp0ai-service && python iniciar_iris.py"

REM Aguardar servidor iniciar
echo [2/2] Aguardando servidor iniciar (15 segundos)...
timeout /t 15 /nobreak >nul

REM Verificar se servidor está rodando
echo.
echo Verificando servidor...
python -c "import requests; import time; max_tries=5; success=False; [print(f'Tentativa {i+1}/{max_tries}...') or (requests.get('http://127.0.0.1:8000/', timeout=3) and (print('✅ Servidor AI está online!') or setattr(__builtins__, 'success', True)) or None) for i in range(max_tries) if not success and (time.sleep(2) or True)]" 2>nul

if errorlevel 1 (
    echo ⚠️  Servidor pode não estar respondendo ainda. Aguarde mais alguns segundos.
) else (
    echo ✅ Servidor AI iniciado com sucesso!
)

echo.
echo ================================================================================
echo PRÓXIMOS PASSOS:
echo 1. Verifique a janela "Iris AI Server" - deve mostrar "Application startup complete"
echo 2. Para iniciar o WhatsApp Bot, execute: cd whatsapp-bot && node index.js
echo ================================================================================
echo.
pause














