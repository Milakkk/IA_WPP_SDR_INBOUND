@echo off
echo Instalando dependencias do bot WhatsApp...
cd /d "%~dp0"

echo.
echo Tentando instalar dependencias...
"C:\Program Files\nodejs\npm.cmd" install whatsapp-web.js qrcode-terminal axios dotenv googleapis --no-audit --no-fund --legacy-peer-deps

echo.
echo Verificando se as dependencias foram instaladas...
if exist "node_modules" (
    echo Dependencias instaladas com sucesso!
    echo.
    echo Ativando humanizacao de respostas...
    set HUMANIZE=true
    set HUMAN_SPLIT_MESSAGES=true
    echo Iniciando o bot...
    node index.js
) else (
    echo.
    echo ERRO: Dependencias nao foram instaladas.
    echo Tente executar manualmente:
    echo npm install whatsapp-web.js qrcode-terminal axios dotenv
    echo.
    pause
)