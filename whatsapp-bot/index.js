console.log('STARTING BOT...');
const path = require('path');
const fs = require('fs');
const qrcode = require('qrcode-terminal');
const { Client, LocalAuth } = require('whatsapp-web.js');
const common = require('./common');
const {
  ALLOWED_CONTACTS,
  AUTO_GREETING_ON_READY,
  sendGreetings,
  scheduleStartupGreetings,
  isAllowed,
  onlyDigits,
  delay,
  forwardToAI,
  transcribeAudio,
  describeImage,
  addContactToDenyList,
  addToHistory,
  setPendingMessage,
  clearPendingMessage,
  getPendingMessage,
  isContactInDenyList,
  isLikelyUnavailableReply,
  notifyEmergencyOnSlack
} = common;

// Caminho FIXO para sessão (usa __dirname para garantir consistência)
const sessionPath = path.join(__dirname, '.wwebjs_auth');
console.log('[SESSION] sessionPath definido como:', sessionPath);


// Contador de tentativas de reconexão
let reconnectAttempts = 0;
let isInitializing = false;
let isDestroyed = false;
const MAX_RECONNECT_ATTEMPTS = 3;

// Função para limpar arquivos bloqueados da sessão (se necessário)
function tryCleanupSession() {
  try {
    const sessionDir = path.join(sessionPath, 'session-restart3');
    if (fs.existsSync(sessionDir)) {
      console.log('[SESSION] Verificando arquivos bloqueados na sessão...');
      const defaultDir = path.join(sessionDir, 'Default');
      if (fs.existsSync(defaultDir)) {
        // Tenta remover arquivos problemáticos
        const problematicFiles = [
          'Cookies-journal',
          'lockfile',
          'SingletonLock',
          'SingletonSocket',
          'SingletonCookie'
        ];

        for (const fileName of problematicFiles) {
          const filePath = path.join(defaultDir, fileName);
          if (fs.existsSync(filePath)) {
            try {
              fs.unlinkSync(filePath);
              console.log(`[SESSION] ✅ Arquivo ${fileName} removido`);
            } catch (e) {
              if (e.code !== 'EBUSY' && e.code !== 'ENOENT') {
                console.log(`[SESSION] ⚠️ Não foi possível remover ${fileName}:`, e.message);
              }
            }
          }
        }
      }

      // Tenta remover lockfile na raiz da sessão
      const lockfile = path.join(sessionDir, 'lockfile');
      if (fs.existsSync(lockfile)) {
        try {
          fs.unlinkSync(lockfile);
          console.log('[SESSION] ✅ lockfile removido');
        } catch (e) {
          if (e.code !== 'EBUSY' && e.code !== 'ENOENT') {
            console.log('[SESSION] ⚠️ Não foi possível remover lockfile:', e.message);
          }
        }
      }
    }
  } catch (e) {
    // Ignora erros de limpeza
  }
}

// Tenta encontrar o Chrome no Windows
function findChromePath() {
  if (process.env.CHROME_PATH) {
    console.log('[PUPPETEER] Usando CHROME_PATH do .env:', process.env.CHROME_PATH);
    const envPath = process.env.CHROME_PATH;
    // Verifica se o caminho do .env existe e é válido
    if (fs.existsSync(envPath)) {
      try {
        // Tenta verificar se é um arquivo executável
        const stats = fs.statSync(envPath);
        if (stats.isFile()) {
          console.log('[PUPPETEER] ✅ Chrome do .env é válido');
          return envPath;
        }
      } catch (e) {
        console.log('[PUPPETEER] ⚠️ Caminho do .env não é válido:', e.message);
      }
    } else {
      console.log('[PUPPETEER] ⚠️ Caminho do .env não existe:', envPath);
    }
  }

  // Caminhos comuns do Chrome no Windows
  const chromePaths = [
    'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
    'C:\\Program Files (x86)\\Google\\Chrome\\Application\\chrome.exe'
  ];

  // Adiciona caminhos baseados em variáveis de ambiente se disponíveis
  if (process.env.LOCALAPPDATA) {
    chromePaths.push(process.env.LOCALAPPDATA + '\\Google\\Chrome\\Application\\chrome.exe');
  }
  if (process.env.PROGRAMFILES) {
    chromePaths.push(process.env.PROGRAMFILES + '\\Google\\Chrome\\Application\\chrome.exe');
  }
  if (process.env['PROGRAMFILES(X86)']) {
    chromePaths.push(process.env['PROGRAMFILES(X86)'] + '\\Google\\Chrome\\Application\\chrome.exe');
  }

  console.log('[PUPPETEER] Procurando Chrome nos caminhos:', chromePaths);

  for (const chromePath of chromePaths) {
    try {
      if (chromePath && fs.existsSync(chromePath)) {
        // Verifica se é um arquivo válido
        const stats = fs.statSync(chromePath);
        if (stats.isFile() && stats.size > 0) {
          console.log('[PUPPETEER] ✅ Chrome encontrado em:', chromePath, '(tamanho:', stats.size, 'bytes)');
          return chromePath;
        }
      }
    } catch (e) {
      console.log('[PUPPETEER] Erro ao verificar caminho', chromePath + ':', e.message);
    }
  }

  console.log('[PUPPETEER] ⚠️ Chrome não encontrado, tentando usar Chromium do Puppeteer');
  return undefined;
}

const chromePath = findChromePath();
console.log('[PUPPETEER] Caminho do Chrome a ser usado:', chromePath || 'Chromium padrão do Puppeteer');

// NÃO cria userDataDir - deixa o whatsapp-web.js gerenciar o perfil do Chrome
// O whatsapp-web.js gerencia o perfil automaticamente e adicionar um userDataDir customizado
// pode causar conflitos e o erro "Failed to launch the browser process!"
console.log('[PUPPETEER] Deixando whatsapp-web.js gerenciar o perfil do Chrome automaticamente');


// Configuração ABSOLUTAMENTE mínima - apenas o essencial
// whatsapp-web.js gerencia TUDO internamente, então não devemos interferir
const puppeteerOptions = {
  headless: 'new',
  args: [
    '--no-sandbox',
    '--disable-setuid-sandbox'
  ]
  // Removido timeout, userDataDir, executablePath - tudo é gerenciado pelo whatsapp-web.js
};

console.log('[PUPPETEER] Configuração mínima - whatsapp-web.js gerencia tudo');

// NÃO especifica executablePath - deixa o whatsapp-web.js decidir
// Especificar executablePath pode causar conflitos com o gerenciamento interno do whatsapp-web.js
// O whatsapp-web.js tentará usar o Chromium embutido primeiro, que é mais confiável
console.log('[PUPPETEER] Deixando whatsapp-web.js escolher o browser (Chromium embutido ou Chrome instalado)');
console.log('[PUPPETEER] Chrome instalado encontrado em:', chromePath || 'não encontrado');
console.log('[PUPPETEER] Nota: whatsapp-web.js gerencia o browser automaticamente');


// Tenta primeiro sem opções do Puppeteer (usa configuração padrão do whatsapp-web.js)
// Se isso falhar, podemos tentar com opções customizadas
const client = new Client({
  authStrategy: new LocalAuth({
    dataPath: sessionPath,
    clientId: 'restart3'  // FIXO - sessão já autenticada
  }),
  restartOnAuthFail: true
  // Removido puppeteer: puppeteerOptions temporariamente para testar configuração padrão
  // Se funcionar, podemos adicionar opções mínimas depois
});


console.log('[SESSION] Diretório de autenticação:', sessionPath);
console.log('[SESSION] Client ID:', process.env.WPP_SESSION_ID || 'iris-session');

process.on('uncaughtException', (e) => {
  const errorMsg = String(e && e.message || e);
  console.log('[UNCAUGHT]', errorMsg);

  // Não tenta reconectar se já está inicializando ou se excedeu tentativas
  if (isInitializing || reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
    console.log('[UNCAUGHT] Limite de tentativas atingido ou já inicializando. Aguardando...');
    return;
  }

  // Ignora erros específicos que não requerem reconexão
  if (errorMsg.includes('Target closed') || errorMsg.includes('browser has disconnected')) {
    console.log('[UNCAUGHT] Erro de navegador desconectado - será tratado pelo handler de disconnected');
    return;
  }

  if (!isDestroyed) {
    try {
      isDestroyed = true;
      client.destroy().catch(() => { });
    } catch { }
  }
});

process.on('unhandledRejection', (e) => {
  const errorMsg = String(e && e.message || e);
  console.log('[UNHANDLED_REJECTION]', errorMsg);

  // Não tenta reconectar se já está inicializando ou se excedeu tentativas
  if (isInitializing || reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
    console.log('[UNHANDLED_REJECTION] Limite de tentativas atingido ou já inicializando. Aguardando...');
    return;
  }

  // Ignora erros específicos que não requerem reconexão imediata
  if (errorMsg.includes('Target closed') ||
    errorMsg.includes('browser has disconnected') ||
    errorMsg.includes('Failed to launch') ||
    errorMsg.includes('EBUSY') ||
    errorMsg.includes('ENOTEMPTY')) {
    console.log('[UNHANDLED_REJECTION] Erro conhecido - aguardando tratamento adequado');
    return;
  }
});

client.on('qr', qr => {
  console.log('\n============================================================');
  console.log('📱 QR CODE RECEBIDO - ESCANEIE COM SEU WHATSAPP');
  console.log('============================================================\n');
  qrcode.generate(qr, { small: true });
  console.log('\n============================================================');
  console.log('💡 Abra o WhatsApp no seu celular:');
  console.log('   1. Menu (3 pontos) > Dispositivos conectados');
  console.log('   2. Conectar um dispositivo');
  console.log('   3. Escaneie o QR code acima');
  console.log('============================================================\n');
});

client.on('authenticated', () => {
  console.log('[SESSION] ✅ Autenticado com sucesso! Sessão salva em:', sessionPath);

  // Reseta contadores quando autentica
  reconnectAttempts = 0;
  isInitializing = false;
  isDestroyed = false;

  if (AUTO_GREETING_ON_READY && ALLOWED_CONTACTS.length) {
    sendGreetings(client);
    scheduleStartupGreetings(client);
  }
});

client.on('auth_failure', msg => {
  console.error('\n[SESSION] ❌ FALHA NA AUTENTICAÇÃO:', msg || 'desconhecido');
  console.error('[SESSION] 💡 A sessão pode estar corrompida ou expirada.');
  console.error('[SESSION] 💡 Se o problema persistir, delete a pasta:', sessionPath);
  console.error('[SESSION] 💡 E escaneie o QR code novamente.\n');
});

client.on('ready', async () => {
  // Reseta contador de tentativas quando conecta com sucesso
  if (typeof initAttempts !== 'undefined') {
    initAttempts = 0;
  }

  // Limpa timeout de loading se existir
  if (loadingTimeout) {
    clearTimeout(loadingTimeout);
    loadingTimeout = null;
  }

  console.log('\n[READY] ✅ BOT PRONTO E CONECTADO AO WHATSAPP!');
  console.log('[READY] ALLOWED_CONTACTS no ready:', ALLOWED_CONTACTS);
  console.log('[READY] Total de números permitidos:', ALLOWED_CONTACTS.length);
  console.log('[READY] client.info:', client.info ? JSON.stringify(client.info, null, 2) : 'sem info');

  // Reseta contadores quando conecta com sucesso
  reconnectAttempts = 0;
  isInitializing = false;
  isDestroyed = false;

  if (AUTO_GREETING_ON_READY && ALLOWED_CONTACTS.length) {
    sendGreetings(client);
    scheduleStartupGreetings(client);
  }

  // NÃO processa mensagens pendentes de sessões anteriores
  // Cada sessão começa do zero, sem memória de conversas passadas
});

client.on('disconnected', (reason) => {
  const reasonStr = String(reason || 'desconhecido');
  console.log('[DISCONNECTED] Desconectado:', reasonStr);

  // Se foi logout, limpa a sessão
  if (reasonStr === 'LOGOUT') {
    console.log('[DISCONNECTED] Logout detectado - sessão pode estar expirada');
    reconnectAttempts = 0; // Reseta contador para permitir nova autenticação
  }

  // Não tenta reconectar se já está inicializando ou excedeu tentativas
  if (isInitializing) {
    console.log('[DISCONNECTED] Já está inicializando, aguardando...');
    return;
  }

  if (reconnectAttempts >= MAX_RECONNECT_ATTEMPTS) {
    console.error('[DISCONNECTED] ❌ Limite de tentativas de reconexão atingido (' + MAX_RECONNECT_ATTEMPTS + ')');
    console.error('[DISCONNECTED] 💡 Pare o bot (Ctrl+C) e reinicie manualmente');
    console.error('[DISCONNECTED] 💡 Se o problema persistir, delete a pasta:', sessionPath);
    return;
  }

  reconnectAttempts++;
  const delay = Math.min(5000 * reconnectAttempts, 30000); // Aumenta delay a cada tentativa (máx 30s)
  console.log(`[DISCONNECTED] Tentativa ${reconnectAttempts}/${MAX_RECONNECT_ATTEMPTS} - Reconectando em ${delay / 1000}s...`);

  // Limpa sessão antes de reconectar
  tryCleanupSession();

  setTimeout(() => {
    if (isInitializing) {
      console.log('[RECONNECT] Já está inicializando, cancelando tentativa duplicada');
      return;
    }

    try {
      isDestroyed = false;
      console.log('[RECONNECT] Tentando reinicializar cliente...');
      client.initialize();
    } catch (e) {
      console.error('[RECONNECT] Erro ao reinicializar:', e.message);
      isInitializing = false;
    }
  }, delay);
});

const sessions = new Map();
const WAIT_BASE_MS = 2000;
const TYPING_GRACE_MAX_MS = 300000; // 5 minutos - espera enquanto usuário está digitando
const TYPING_RECENT_MS = 20000;
const INACTIVITY_WINDOW_MS = 6000; // Espera 6s para agrupar múltiplas mensagens do cliente
const TYPING_CHECK_MS = 3000; // Espera 3s após mensagem para verificar se vai digitar
const TYPING_CHECK_INTERVAL_MS = 2000; // Verifica a cada 2s se ainda está digitando

const botSentMessageIds = new Map();
const MAX_TRACKED_BOT_SENT_IDS = 2000;

function normalizeAIResult(raw) {
  if (typeof raw === 'string') {
    return { reply: raw, automation: null };
  }
  if (raw && typeof raw === 'object') {
    return {
      reply: String(raw.reply || ''),
      automation: raw.automation && typeof raw.automation === 'object' ? raw.automation : null
    };
  }
  return { reply: '', automation: null };
}

function applyAIAutomation(contactId, automation) {
  if (!automation || typeof automation !== 'object') return;
  if (automation.add_to_denylist === true) {
    const reason = String(automation.reason || 'automation_flag');
    addContactToDenyList(contactId, reason);
    console.log('[AUTOMATION] Contato adicionado na denylist:', contactId, 'motivo:', reason);
  }
}

function trackBotSentMessage(sentMessage) {
  const sentId = sentMessage?.id?._serialized;
  if (!sentId) return;
  botSentMessageIds.set(sentId, Date.now());
  if (botSentMessageIds.size > MAX_TRACKED_BOT_SENT_IDS) {
    const sorted = [...botSentMessageIds.entries()].sort((a, b) => (a[1] || 0) - (b[1] || 0));
    const overflow = sorted.slice(0, botSentMessageIds.size - MAX_TRACKED_BOT_SENT_IDS);
    for (const [id] of overflow) botSentMessageIds.delete(id);
  }
}

client.on('message', async msg => {
  try {
    if (!String(msg.from || '').endsWith('@c.us')) return;
    const fromDigits = onlyDigits(msg.from);
    if (msg.fromMe) {
      const msgId = msg?.id?._serialized;
      if (msgId && botSentMessageIds.has(msgId)) {
        return;
      }
      addContactToDenyList(fromDigits, 'manual_operator_reply');
      console.log('[MANUAL_LOCK] Mensagem manual detectada; contato bloqueado por denylist:', fromDigits);
      return;
    }
    console.log('[MSG] Recebida de:', fromDigits, 'Mensagem:', (msg.body || '').slice(0, 120));
    console.log('[MSG] msg.from completo:', msg.from);
    console.log('[MSG] Verificando se está na allowlist...');
    if (!isAllowed(msg.from)) {
      console.log('[BLOCKED]', fromDigits, 'NÃO está na allowlist');
      console.log('[BLOCKED] Allowlist atual:', ALLOWED_CONTACTS);
      console.log('[BLOCKED] Tipo de fromDigits:', typeof fromDigits, 'Valor:', fromDigits);
      return;
    }
    if (isContactInDenyList(fromDigits)) {
      console.log('[DENYLIST]', fromDigits, 'bloqueado por denylist. Não vou responder automaticamente.');
      return;
    }
    console.log('[ALLOWED]', fromDigits, 'permitido, processando mensagem...');

    let s = sessions.get(msg.from);
    if (!s) {
      s = { buffer: [], timer: null, startedAt: 0, lastTyping: 0, lastMsgAt: 0, immediate: false, processing: false };
      sessions.set(msg.from, s);
    }

    // Se já está processando, adiciona ao buffer e retorna (não processa novamente)
    if (s.processing) {
      s.buffer.push(String(msg.body || '').trim());
      s.lastMsgAt = Date.now();
      console.log('[BUFFER]', fromDigits, 'mensagem adicionada ao buffer (processando)');
      return;
    }

    s.buffer.push(String(msg.body || '').trim());
    s.lastMsgAt = Date.now();
    // Quando recebe nova mensagem, verifica se parou de digitar
    // Se passou mais de 2s desde o último typing, considera que parou e processa imediatamente
    const now = Date.now();
    const timeSinceLastTyping = s.lastTyping ? (now - s.lastTyping) : TYPING_GRACE_MAX_MS;
    if (timeSinceLastTyping >= TYPING_CHECK_INTERVAL_MS) {
      // Passou mais de 2s desde o último typing - considera que parou de digitar
      s.lastTyping = 0;
      console.log('[MSG_RECEIVED]', fromDigits, 'nova mensagem recebida e cliente parou de digitar - será processada após agrupamento');
    }
    // NÃO mostra "digitando" imediatamente - espera agrupar todas as mensagens primeiro
    if (msg.hasMedia && (msg.type === 'audio' || msg.type === 'ptt')) {
      try {
        const media = await msg.downloadMedia();
        const t = await transcribeAudio(media.data, media.mimetype);
        if (t) s.buffer.push(t);
        console.log('[TRANSCRIBE]', fromDigits, String(t || '').slice(0, 200));
        s.immediate = true;
      } catch (e) {
        console.log('ERROR', String(e.message || e));
        s.immediate = true;
      }
    }
    if (msg.hasMedia && msg.type === 'image') {
      try {
        const media = await msg.downloadMedia();
        const caption = String(msg.body || '').trim();
        const imageDescription = await describeImage(media.data, media.mimetype, caption);
        if (caption) {
          s.buffer.push(`Legenda enviada pelo cliente: ${caption}`);
        }
        if (imageDescription) {
          s.buffer.push(`Descricao detalhada da imagem enviada pelo cliente: ${imageDescription}`);
        } else {
          s.buffer.push('Cliente enviou uma imagem, mas nao foi possivel extrair a descricao automaticamente.');
        }
        console.log('[IMAGE]', fromDigits, 'imagem processada para contexto');
        s.immediate = true;
      } catch (e) {
        console.log('[IMAGE_ERROR]', String(e.message || e));
        s.buffer.push('Cliente enviou uma imagem, mas houve erro no processamento automatico.');
        s.immediate = true;
      }
    }
    if (msg.hasMedia && msg.type === 'video') {
      return;
    }
    if (s.timer) clearTimeout(s.timer);

    const schedule = async () => {
      try {
        // Verifica se há novas mensagens desde que o timer foi agendado
        const now = Date.now();
        const sinceLastMsg = s.lastMsgAt ? (now - s.lastMsgAt) : INACTIVITY_WINDOW_MS;
        const timeSinceTyping = s.lastTyping ? (now - s.lastTyping) : TYPING_GRACE_MAX_MS;

        // Se passou menos de 3s desde a última mensagem, espera para ver se vai digitar
        if (sinceLastMsg < TYPING_CHECK_MS) {
          const waitForTyping = TYPING_CHECK_MS - sinceLastMsg;
          console.log('[WAIT_TYPING]', fromDigits, 'esperando', Math.round(waitForTyping / 1000), 's para verificar se vai digitar');
          s.timer = setTimeout(schedule, waitForTyping);
          return;
        }

        // Após 3s, verifica se está digitando
        const isTyping = s.lastTyping && timeSinceTyping < TYPING_GRACE_MAX_MS;
        let waitMs = 0;

        if (isTyping) {
          // Usuário está digitando - espera até 5 minutos desde o último typing
          waitMs = Math.max(0, TYPING_GRACE_MAX_MS - timeSinceTyping);
          console.log('[TYPING]', fromDigits, 'usuário digitando, esperando mais', Math.round(waitMs / 1000), 's (máximo 5min)');
        } else {
          // Não está digitando - espera tempo normal para agrupar mensagens (6s)
          waitMs = Math.max(0, INACTIVITY_WINDOW_MS - sinceLastMsg);
          console.log('[WAIT_GROUP]', fromDigits, 'esperando', Math.round(waitMs / 1000), 's para agrupar mensagens');
        }

        if (waitMs > 0) {
          // Verifica a cada 2s se ainda está digitando ou se chegou nova mensagem
          s.timer = setTimeout(schedule, Math.min(waitMs, TYPING_CHECK_INTERVAL_MS));
          return;
        }

        // Verifica novamente se chegou nova mensagem enquanto esperava
        const finalCheck = Date.now();
        const finalSinceLastMsg = s.lastMsgAt ? (finalCheck - s.lastMsgAt) : INACTIVITY_WINDOW_MS;
        const finalTimeSinceTyping = s.lastTyping ? (finalCheck - s.lastTyping) : TYPING_GRACE_MAX_MS;
        const stillTyping = s.lastTyping && finalTimeSinceTyping < TYPING_GRACE_MAX_MS;

        // Se chegou nova mensagem enquanto esperava, processa imediatamente (não espera mais)
        if (finalSinceLastMsg < INACTIVITY_WINDOW_MS && !stillTyping) {
          // Nova mensagem chegou e parou de digitar - processa imediatamente
          console.log('[NEW_MSG]', fromDigits, 'nova mensagem detectada e parou de digitar - processando imediatamente');
          // Continua para processar
        } else if (stillTyping) {
          // Ainda está digitando, continua esperando
          const remainingWait = Math.max(0, TYPING_GRACE_MAX_MS - finalTimeSinceTyping);
          console.log('[STILL_TYPING]', fromDigits, 'ainda digitando, esperando mais', Math.round(remainingWait / 1000), 's');
          s.timer = setTimeout(schedule, Math.min(remainingWait, TYPING_CHECK_INTERVAL_MS));
          return;
        } else if (finalSinceLastMsg < INACTIVITY_WINDOW_MS) {
          // Ainda há mensagens chegando mas não está digitando, espera mais um pouco
          const remainingWait = INACTIVITY_WINDOW_MS - finalSinceLastMsg;
          console.log('[WAIT_MORE]', fromDigits, 'nova mensagem detectada, esperando mais', Math.round(remainingWait / 1000), 's');
          s.timer = setTimeout(schedule, Math.min(remainingWait, TYPING_CHECK_INTERVAL_MS));
          return;
        }

        // Agora sim, processa todas as mensagens do buffer
        if (s.buffer.length === 0) {
          console.log('[SKIP]', fromDigits, 'buffer vazio');
          return;
        }

        s.processing = true; // Marca como processando para evitar processamento duplicado
        const chat = await msg.getChat();
        // await chat.sendStateTyping();
        const merged = s.buffer.filter(Boolean).join('. ');
        s.buffer = [];
        s.startedAt = 0;

        if (isContactInDenyList(fromDigits)) {
          console.log('[DENYLIST]', fromDigits, 'bloqueado por denylist antes do processamento final.');
          s.processing = false;
          return;
        }

        // Salva mensagem do usuário no histórico
        addToHistory(fromDigits, 'user', merged);
        setPendingMessage(fromDigits, merged);

        console.log('[FORWARD]', fromDigits, '-> IA');

        // Tenta enviar com retry
        let aiReply = '';
        let aiAutomation = null;
        let attempts = 0;
        const maxAttempts = 2;

        while (attempts < maxAttempts) {
          try {
            attempts++;
            const aiRaw = await forwardToAI(merged, fromDigits, { structured: true });
            const normalized = normalizeAIResult(aiRaw);
            aiReply = normalized.reply;
            aiAutomation = normalized.automation;
            break; // Sucesso, sai do loop
          } catch (retryErr) {
            console.log('[RETRY]', fromDigits, 'tentativa', attempts, 'de', maxAttempts, '-', retryErr.message);
            if (attempts >= maxAttempts) throw retryErr;
            await new Promise(r => setTimeout(r, 2000)); // Espera 2s antes de tentar novamente
          }
        }

        // Limpa mensagem pendente e salva resposta
        clearPendingMessage(fromDigits);
        if (isLikelyUnavailableReply(aiReply)) {
          console.log('[SUPPRESS]', fromDigits, 'resposta suprimida por indisponibilidade detectada');
          await notifyEmergencyOnSlack('fallback_auto_reply_suppressed', {
            contactId: fromDigits,
            reason: 'Mensagem de indisponibilidade/erro detectada na resposta da IA',
            source: 'wweb-fallback'
          });
          s.processing = false;
          return;
        }
        addToHistory(fromDigits, 'assistant', aiReply);

        // ENVIA APENAS UMA MENSAGEM COMPLETA (não em partes)
        // Remove quebras de linha extras e envia tudo de uma vez
        const finalMessage = aiReply.trim().replace(/\n{3,}/g, '\n\n');
        console.log('[REPLY]', fromDigits, 'enviando mensagem única completa');

        // Simula digitação antes de enviar
        // await chat.sendStateTyping();
        const base = 400;
        const perChar = 20;
        const max = 3000;
        const jitter = Math.floor(Math.random() * 500);
        const typingDelay = Math.min(base + finalMessage.length * perChar + jitter, max);
        await new Promise(r => setTimeout(r, typingDelay));

        console.log('[OUT]', fromDigits, finalMessage.substring(0, 100) + '...');
        const sentMsg = await client.sendMessage(msg.from, finalMessage, { sendSeen: false });
        trackBotSentMessage(sentMsg);
        applyAIAutomation(fromDigits, aiAutomation);
        // await chat.clearState();
        s.processing = false; // Libera para processar novas mensagens
      } catch (e) {
        console.log('ERROR', String(e.message || e));
        // Mantém mensagem pendente para retry no próximo reinício
        console.log('[PERSIST] Mensagem pendente salva para', fromDigits);
        await notifyEmergencyOnSlack('fallback_auto_reply_failed', {
          contactId: fromDigits,
          reason: String(e.message || e),
          source: 'wweb-fallback'
        });
        s.processing = false; // Libera mesmo em caso de erro
      }
    };
    s.timer = setTimeout(schedule, WAIT_BASE_MS);
  } catch (e) {
    console.log('ERROR', String(e.message || e));
  }
});

client.on('typing', chat => {
  try {
    const id = chat && chat.id && chat.id._serialized ? chat.id._serialized : null;
    if (!id) return;
    const s = sessions.get(id);
    if (s) {
      s.lastTyping = Date.now();
      const fromDigits = onlyDigits(id);
      console.log('[TYPING]', fromDigits, 'usuário está digitando - esperando até 5min');
      // Reseta o timer para esperar mais quando detecta typing
      if (s.timer) {
        clearTimeout(s.timer);
        // Reagenda verificando typing a cada 2 segundos
        const checkTyping = async () => {
          const now = Date.now();
          const timeSinceTyping = s.lastTyping ? (now - s.lastTyping) : TYPING_GRACE_MAX_MS;
          const isTyping = s.lastTyping && timeSinceTyping < TYPING_GRACE_MAX_MS;

          if (isTyping) {
            // Ainda está digitando, verifica novamente em 2s
            const remainingWait = Math.max(0, TYPING_GRACE_MAX_MS - timeSinceTyping);
            console.log('[TYPING_CHECK]', fromDigits, 'ainda digitando, verificando novamente em', Math.min(remainingWait, TYPING_CHECK_INTERVAL_MS) / 1000, 's');
            s.timer = setTimeout(checkTyping, Math.min(remainingWait, TYPING_CHECK_INTERVAL_MS));
          } else {
            // Parou de digitar ou passou 5min, processa imediatamente
            console.log('[TYPING_STOPPED]', fromDigits, 'parou de digitar ou passou 5min - processando imediatamente');
            s.timer = null;
            const schedule = async () => {
              try {
                const now2 = Date.now();
                const sinceLastMsg = s.lastMsgAt ? (now2 - s.lastMsgAt) : INACTIVITY_WINDOW_MS;
                // Se chegou nova mensagem recentemente, espera um pouco para agrupar
                const waitMs = Math.max(0, INACTIVITY_WINDOW_MS - sinceLastMsg);
                if (waitMs > 0) {
                  s.timer = setTimeout(schedule, waitMs);
                  return;
                }
                const chatObj = await client.getChatById(id);
                // await chatObj.sendStateTyping();
                const merged = s.buffer.filter(Boolean).join('. ');
                s.buffer = [];
                s.startedAt = 0;
                if (isContactInDenyList(fromDigits)) {
                  console.log('[DENYLIST]', fromDigits, 'bloqueado por denylist antes do processamento via typing.');
                  return;
                }
                addToHistory(fromDigits, 'user', merged);
                setPendingMessage(fromDigits, merged);
                console.log('[FORWARD]', fromDigits, '-> IA');
                const aiRaw = await forwardToAI(merged, fromDigits, { structured: true });
                const normalized = normalizeAIResult(aiRaw);
                const aiReply = normalized.reply;
                clearPendingMessage(fromDigits);
                if (isLikelyUnavailableReply(aiReply)) {
                  console.log('[SUPPRESS]', fromDigits, 'resposta suprimida por indisponibilidade detectada (typing flow)');
                  await notifyEmergencyOnSlack('fallback_auto_reply_suppressed', {
                    contactId: fromDigits,
                    reason: 'Mensagem de indisponibilidade/erro detectada na resposta da IA',
                    source: 'wweb-fallback'
                  });
                  return;
                }
                addToHistory(fromDigits, 'assistant', aiReply);

                // ENVIA APENAS UMA MENSAGEM COMPLETA (não em partes)
                const finalMessage = aiReply.trim().replace(/\n{3,}/g, '\n\n');
                // await chatObj.sendStateTyping();
                const typingDelay = Math.min(400 + finalMessage.length * 20, 3000);
                await delay(typingDelay);
                const sentMsg = await client.sendMessage(id, finalMessage, { sendSeen: false });
                trackBotSentMessage(sentMsg);
                applyAIAutomation(fromDigits, normalized.automation);
                // await chatObj.clearState();
              } catch (e) {
                console.log('[SCHEDULE_ERROR]', e.message);
                await notifyEmergencyOnSlack('fallback_auto_reply_failed', {
                  contactId: fromDigits,
                  reason: String(e.message || e),
                  source: 'wweb-fallback'
                });
              }
            };
            schedule();
          }
        };
        s.timer = setTimeout(checkTyping, TYPING_CHECK_INTERVAL_MS);
      }
    }
  } catch (e) {
    console.log('[TYPING_ERROR]', e.message);
  }
});

let loadingTimeout = null;
let lastLoadingPercent = 0;

client.on('loading_screen', (percent, message) => {
  console.log('[LOADING] Carregando WhatsApp Web:', percent + '%', message || '');
  lastLoadingPercent = percent;

  // Limpa timeout anterior
  if (loadingTimeout) {
    clearTimeout(loadingTimeout);
  }

  // Se chegou a 99% ou mais, aguarda até 30 segundos e força ready se necessário
  if (percent >= 99) {
    loadingTimeout = setTimeout(() => {
      console.log('[LOADING] [TIMEOUT] Carregamento travou em 99% por mais de 30s, verificando se está pronto...');
      // Verifica se o cliente está realmente pronto mesmo sem o evento ready
      if (client.info) {
        console.log('[LOADING] [OK] Cliente parece estar pronto, continuando...');
      } else {
        console.log('[LOADING] [AVISO] Cliente ainda não está pronto, mas continuando mesmo assim...');
      }
    }, 30000); // 30 segundos
  }
});

// Tenta limpar arquivos bloqueados antes de inicializar
tryCleanupSession();

// Contador de tentativas para evitar loop infinito
let initAttempts = 0;
const MAX_INIT_ATTEMPTS = 5; // Máximo de 5 tentativas

// Função para inicializar o cliente com tratamento de erros
function initializeClient() {
  if (isInitializing) {
    console.log('[INIT] Já está inicializando, ignorando chamada duplicada');
    return;
  }

  // Verifica se excedeu o limite de tentativas
  if (initAttempts >= MAX_INIT_ATTEMPTS) {
    console.error('[INIT] ❌ Limite de tentativas excedido (' + MAX_INIT_ATTEMPTS + '). Parando tentativas.');
    console.error('[INIT] 💡 Por favor, verifique:');
    console.error('[INIT]   1. O Chrome está instalado e acessível?');
    console.error('[INIT]   2. Há processos Chrome bloqueados que precisam ser finalizados?');
    console.error('[INIT]   3. O caminho do Chrome está correto no .env?');
    console.error('[INIT] 💡 Reinicie o bot manualmente após corrigir o problema.');
    isInitializing = false;
    return;
  }

  initAttempts++;
  console.log('[INIT] Tentativa', initAttempts, 'de', MAX_INIT_ATTEMPTS);
  isInitializing = true;
  isDestroyed = false;
  reconnectAttempts = 0; // Reseta contador quando inicia manualmente

  // Limpa processos Chrome antes de inicializar (mais agressivo)
  const { execSync } = require('child_process');
  let chromeProcesses = 0;
  try {
    const result = execSync('tasklist /FI "IMAGENAME eq chrome.exe"', { encoding: 'utf-8', timeout: 3000 });
    chromeProcesses = (result.match(/chrome\.exe/g) || []).length;
  } catch (e) {
    chromeProcesses = -1;
  }

  if (chromeProcesses > 0) {
    console.log('[INIT] [CLEANUP] Encontrados', chromeProcesses, 'processos Chrome. Tentando finalizar...');
    try {
      execSync('taskkill /F /IM chrome.exe /T', { encoding: 'utf-8', timeout: 5000, stdio: 'ignore' });
      // Aguarda sincronamente para garantir que os processos foram finalizados
      const startWait = Date.now();
      while (Date.now() - startWait < 2000) {
        // Busy wait para garantir que os processos foram finalizados
      }
      console.log('[INIT] [CLEANUP] Processos Chrome finalizados');
    } catch (e2) {
      console.log('[INIT] [CLEANUP] Erro ao finalizar processos Chrome:', e2.message);
    }
  }

  console.log('[INIT] Inicializando cliente WhatsApp...');
  client.initialize()
    .then(() => {
      console.log('[INIT] ✅ Cliente inicializado com sucesso');
      console.log('[INIT] client.info após init:', client.info ? JSON.stringify(client.info, null, 2) : 'sem info');
      console.log('[INIT] Aguardando autenticação ou QR code...');
      isInitializing = false;

      // Timeout de segurança: se não receber 'ready' em 60 segundos após autenticação, força verificação
      setTimeout(() => {
        if (client.info && !client.info.wid) {
          console.log('[INIT] [TIMEOUT] Cliente autenticado mas sem evento ready após 60s, verificando estado...');
          // Tenta verificar se está realmente pronto
          client.getState().then(state => {
            console.log('[INIT] [TIMEOUT] Estado do cliente:', state);
            if (state === 'CONNECTED') {
              console.log('[INIT] [TIMEOUT] Cliente está CONECTADO, mas evento ready não foi disparado');
            }
          }).catch(e => {
            console.log('[INIT] [TIMEOUT] Erro ao verificar estado:', e.message);
          });
        }
      }, 60000); // 60 segundos
    })
    .catch(e => {
      isInitializing = false;
      const errorMsg = String(e.message || e);
      console.error('[INIT] ❌ Erro ao inicializar cliente:', errorMsg);
      console.error('[INIT] Tipo do erro:', e.constructor.name);
      console.error('[INIT] Stack completo:', e.stack);

      // Tenta capturar mais detalhes do erro
      if (e.cause) {
        console.error('[INIT] Causa do erro:', e.cause);
      }
      if (e.code) {
        console.error('[INIT] Código do erro:', e.code);
      }


      if (errorMsg.includes('EBUSY') || errorMsg.includes('locked') || errorMsg.includes('ENOTEMPTY')) {
        console.error('[INIT] 💡 Arquivo de sessão está bloqueado. Tentando limpar...');
        tryCleanupSession();
        if (initAttempts < MAX_INIT_ATTEMPTS) {
          console.error('[INIT] Tentando novamente em 5 segundos... (tentativa', initAttempts, 'de', MAX_INIT_ATTEMPTS + ')');
          setTimeout(() => {
            if (!isInitializing) {
              initializeClient();
            }
          }, 5000);
        } else {
          console.error('[INIT] ❌ Limite de tentativas atingido. Parando.');
        }
      } else if (errorMsg.includes('Failed to launch')) {
        console.error('[INIT] 💡 Erro ao iniciar o Chrome. Verifique:');
        console.error('[INIT]   1. O Chrome está instalado?');
        console.error('[INIT]   2. O caminho está correto?', chromePath || 'Chromium padrão');
        console.error('[INIT]   3. Há processos Chrome bloqueados?');

        if (initAttempts < MAX_INIT_ATTEMPTS) {
          console.error('[INIT] Tentando novamente em 10 segundos... (tentativa', initAttempts, 'de', MAX_INIT_ATTEMPTS + ')');
          setTimeout(() => {
            if (!isInitializing) {
              initializeClient();
            }
          }, 10000);
        } else {
          console.error('[INIT] ❌ Limite de tentativas atingido. Parando.');
        }
      } else {
        console.error('[INIT] Stack:', e.stack);
        if (initAttempts < MAX_INIT_ATTEMPTS) {
          console.error('[INIT] Tentando novamente em 5 segundos... (tentativa', initAttempts, 'de', MAX_INIT_ATTEMPTS + ')');
          setTimeout(() => {
            if (!isInitializing) {
              initializeClient();
            }
          }, 5000);
        } else {
          console.error('[INIT] ❌ Limite de tentativas atingido. Parando.');
        }
      }
    });
}

// Inicia o cliente
initializeClient();
console.log('[INIT] Aguardando eventos...');

// ===============================================
// API SERVER FOR OUTBOUND MESSAGES
// ===============================================
const express = require('express');
const bodyParser = require('body-parser');
const cors = require('cors');

const app = express();
const PORT = process.env.BOT_PORT || 3000;

app.use(cors());
app.use(bodyParser.json());

app.post('/send-message', async (req, res) => {
  const { phone, message, manual_lock } = req.body;

  if (!phone || !message) {
    return res.status(400).json({ error: 'Phone and message are required' });
  }

  try {
    const shouldManualLock = manual_lock !== false;
    const formattedPhone = phone.includes('@') ? phone : `${onlyDigits(phone)}@c.us`;
    
    // Check allowlist
    if (!isAllowed(formattedPhone)) {
        console.log(`[API] Blocked attempt to send to ${formattedPhone} (not in allowlist)`);
        return res.status(403).json({ error: 'Number not in allowlist' });
    }

    console.log(`[API] Sending message to ${formattedPhone}: ${message.substring(0, 50)}...`);
    
    const sentMessage = await client.sendMessage(formattedPhone, message);
    trackBotSentMessage(sentMessage);
    
    // Add to history
    const digits = onlyDigits(formattedPhone);
    addToHistory(digits, 'assistant', message);
    if (shouldManualLock) {
      addContactToDenyList(digits, 'manual_operator_api');
    }
    
    res.json({ success: true, status: 'Message sent', manual_lock_applied: shouldManualLock });
  } catch (error) {
    console.error('[API] Error sending message:', error);
    res.status(500).json({ error: error.message });
  }
});

app.listen(PORT, () => {
  console.log(`[API] WhatsApp Bot API running on port ${PORT}`);
});
