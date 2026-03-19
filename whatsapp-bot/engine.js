const path = require('path');
const { spawn } = require('child_process');
const express = require('express');
const bodyParser = require('body-parser');
const cors = require('cors');
const axios = require('axios');
require('dotenv').config({ path: path.resolve(__dirname, '..', '.env') });
const BaileysDriver = require('./baileys-driver');
const telemetry = require('./telemetry');
const {
  onlyDigits,
  canonicalPhone,
  isAllowed,
  addToHistory,
  addContactToDenyList,
  loadConversations,
  saveConversations
} = require('./common');

const FALLBACK_TIMEOUT_MS = 5 * 60 * 1000; // 5 minutos
const fallbackScript = path.join(__dirname, 'index.js');
const ENABLE_WWEB_FALLBACK = String(process.env.BAILEYS_ENABLE_WWEB_FALLBACK || 'false').toLowerCase() === 'true';
const OUTAGE_ALERT_DELAY_MS = Math.max(
  1,
  Number(process.env.BAILEYS_OUTAGE_ALERT_MINUTES || 10)
) * 60 * 1000;
const SLACK_ALERT_TARGET = String(
  process.env.BAILEYS_ALERT_SLACK_TARGET || 'engineering@example.com'
).trim();
const SLACK_BOT_TOKEN = String(process.env.SLACK_BOT_TOKEN || '').trim();

const driver = new BaileysDriver();
let fallbackTimer = null;
let fallbackProcess = null;
let fallbackActive = false;
let outageStartedAt = null;
let outageAlertTimer = null;
let outageAlertSent = false;
let lastOutageReason = 'desconhecido';
const app = express();
const PORT = process.env.BOT_PORT || 3000;
const LOCK_FILE = path.join(__dirname, '.engine.lock');
let lockAcquired = false;

app.use(cors());
app.use(bodyParser.json());

function pidIsRunning(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (_error) {
    return false;
  }
}

function acquireInstanceLock() {
  const currentPid = process.pid;
  try {
    if (require('fs').existsSync(LOCK_FILE)) {
      const raw = require('fs').readFileSync(LOCK_FILE, 'utf8').trim();
      const oldPid = Number(raw || 0);
      if (oldPid && oldPid !== currentPid && pidIsRunning(oldPid)) {
        throw new Error(`Outra instância já está rodando (PID ${oldPid})`);
      }
    }
    require('fs').writeFileSync(LOCK_FILE, String(currentPid), 'utf8');
    lockAcquired = true;
    telemetry.increment('restarts');
    telemetry.setLast({ last_restart_at: new Date().toISOString() });
    return true;
  } catch (error) {
    console.error('[ENGINE] Falha ao adquirir lock de instância:', error.message);
    return false;
  }
}

function releaseInstanceLock() {
  if (!lockAcquired) return;
  try {
    if (require('fs').existsSync(LOCK_FILE)) {
      const raw = require('fs').readFileSync(LOCK_FILE, 'utf8').trim();
      if (raw === String(process.pid)) {
        require('fs').unlinkSync(LOCK_FILE);
      }
    }
  } catch (_error) {
    // ignore
  }
  lockAcquired = false;
}

app.post('/send-message', async (req, res) => {
  const { phone, message, manual_lock } = req.body || {};
  if (!phone || !message) {
    return res.status(400).json({ error: 'Phone and message are required' });
  }

  const digits = canonicalPhone(phone) || onlyDigits(phone);
  if (!isAllowed(digits)) {
    console.log(`[API] Blocked attempt to send to ${digits} (not in allowlist)`);
    return res.status(403).json({ error: 'Number not in allowlist' });
  }

  if (!driver.isConnectionStable()) {
    const health = driver.getHealthSnapshot();
    console.warn('[API] send-message recusado: Baileys indisponível', health);
    return res.status(503).json({
      error: 'Baileys indisponivel no momento',
      health
    });
  }

  try {
    const shouldManualLock = manual_lock !== false;
    const sent = await driver.sendMessageToPhone(digits, message);
    if (sent.queued) {
      const health = driver.getHealthSnapshot();
      console.warn('[API] send-message enfileirado; tratando como indisponibilidade transitória', {
        to: sent.jid,
        digits: sent.digits,
        health
      });
      return res.status(503).json({
        error: 'Mensagem enfileirada por indisponibilidade transitória do Baileys',
        queued: true,
        to: sent.jid,
        health
      });
    }

    addToHistory(sent.digits, 'assistant', String(message));
    if (shouldManualLock) {
      addContactToDenyList(sent.digits, 'manual_operator_api');
      driver.registerManualLock(sent.digits, 'manual_operator_api', sent.jid);
    }
    return res.json({
      success: true,
      status: 'Message sent',
      to: sent.jid,
      manual_lock_applied: shouldManualLock
    });
  } catch (error) {
    console.error('[API] Error sending message:', error.message);
    return res.status(500).json({ error: error.message });
  }
});

app.get('/health', (_req, res) => {
  const health = driver.getHealthSnapshot();
  return res.status(health.state === 'open' ? 200 : 503).json({
    ok: health.state === 'open',
    fallback_enabled: ENABLE_WWEB_FALLBACK,
    fallback_active: fallbackActive,
    fallback_timer_active: Boolean(fallbackTimer),
    health
  });
});

app.get('/metrics', (_req, res) => {
  return res.json(telemetry.snapshot({
    health: driver.getHealthSnapshot(),
    fallback_enabled: ENABLE_WWEB_FALLBACK,
    fallback_active: fallbackActive
  }));
});

function handleBaileysUp() {
  console.log('[ENGINE] Baileys está saudável');
  telemetry.setLast({ health_state: 'open', last_error_reason: null });
  telemetry.recordEvent({ event_type: 'connection_open', source: 'engine', decision: 'healthy' });
  outageStartedAt = null;
  outageAlertSent = false;
  lastOutageReason = 'desconhecido';
  if (outageAlertTimer) {
    clearTimeout(outageAlertTimer);
    outageAlertTimer = null;
  }
  if (fallbackTimer) {
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
  }
  if (fallbackActive) {
    console.log('[ENGINE] Parando fallback (wweb) agora que Baileys está de volta');
    stopFallback();
  }
}

function extractOutageReason(context = {}) {
  const statusCode =
    Number(context?.lastDisconnect?.error?.output?.statusCode || 0) ||
    Number(context?.update?.lastDisconnect?.error?.output?.statusCode || 0);
  const message =
    context?.lastDisconnect?.error?.message ||
    context?.update?.lastDisconnect?.error?.message ||
    context?.error?.message ||
    '';
  if (statusCode) return `status=${statusCode}${message ? ` (${message})` : ''}`;
  if (message) return message;
  return 'sem detalhe';
}

async function resolveSlackChannel(target, token) {
  if (!target || !token) return null;
  const sid = String(target).trim();
  if (sid.startsWith('D')) {
    return sid;
  }
  if (sid.startsWith('U')) {
    const openResp = await axios.post(
      'https://slack.com/api/conversations.open',
      new URLSearchParams({ users: sid }).toString(),
      {
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/x-www-form-urlencoded'
        },
        timeout: 15000
      }
    );
    return openResp?.data?.channel?.id || null;
  }
  if (sid.includes('@')) {
    const lookupResp = await axios.get('https://slack.com/api/users.lookupByEmail', {
      headers: { Authorization: `Bearer ${token}` },
      params: { email: sid },
      timeout: 15000
    });
    const uid = lookupResp?.data?.user?.id;
    if (!uid) return null;
    const openResp = await axios.post(
      'https://slack.com/api/conversations.open',
      new URLSearchParams({ users: uid }).toString(),
      {
        headers: {
          Authorization: `Bearer ${token}`,
          'Content-Type': 'application/x-www-form-urlencoded'
        },
        timeout: 15000
      }
    );
    return openResp?.data?.channel?.id || null;
  }
  return null;
}

async function sendOutageAlertToSlack() {
  if (outageAlertSent) return;
  outageAlertSent = true;
  if (!SLACK_BOT_TOKEN || !SLACK_ALERT_TARGET) {
    console.warn('[ENGINE] Alerta Slack não enviado: SLACK_BOT_TOKEN/BAILEYS_ALERT_SLACK_TARGET ausentes.');
    return;
  }

  const health = driver.getHealthSnapshot();
  const startedAt = outageStartedAt ? new Date(outageStartedAt).toISOString() : 'desconhecido';
  const text = [
    ':rotating_light: *Alerta Íris/WhatsApp Bot*',
    `Baileys indisponível há mais de ${Math.round(OUTAGE_ALERT_DELAY_MS / 60000)} minutos.`,
    `Início da indisponibilidade: ${startedAt}`,
    `Motivo mais recente: ${lastOutageReason}`,
    `Health: ${JSON.stringify(health)}`,
    `Host: ${process.env.HOSTNAME || 'local'}`
  ].join('\n');

  try {
    const channel = await resolveSlackChannel(SLACK_ALERT_TARGET, SLACK_BOT_TOKEN);
    if (!channel) {
      console.warn('[ENGINE] Alerta Slack não enviado: canal/DM não resolvido para', SLACK_ALERT_TARGET);
      return;
    }
    const postResp = await axios.post(
      'https://slack.com/api/chat.postMessage',
      new URLSearchParams({ channel, text }).toString(),
      {
        headers: {
          Authorization: `Bearer ${SLACK_BOT_TOKEN}`,
          'Content-Type': 'application/x-www-form-urlencoded'
        },
        timeout: 15000
      }
    );
    if (!postResp?.data?.ok) {
      console.warn('[ENGINE] Falha ao enviar alerta Slack:', postResp?.data || 'resposta inválida');
      outageAlertSent = false;
      return;
    }
    console.log('[ENGINE] Alerta de indisponibilidade enviado ao Slack para', SLACK_ALERT_TARGET);
  } catch (error) {
    outageAlertSent = false;
    console.warn('[ENGINE] Erro ao enviar alerta Slack:', error?.response?.data || error?.message || error);
  }
}

function ensureOutageAlertTimer() {
  if (outageAlertTimer) return;
  outageAlertTimer = setTimeout(() => {
    outageAlertTimer = null;
    const health = driver.getHealthSnapshot();
    if (health.state !== 'open') {
      sendOutageAlertToSlack().catch(err => {
        console.warn('[ENGINE] Erro não tratado ao enviar alerta Slack:', err?.message || err);
      });
    }
  }, OUTAGE_ALERT_DELAY_MS);
}

function handleBaileysDown(context = {}) {
  lastOutageReason = extractOutageReason(context);
  telemetry.setLast({ health_state: 'down', last_error_reason: lastOutageReason });
  telemetry.recordEvent({
    event_type: 'connection_down',
    source: 'engine',
    decision: 'degraded',
    reason: lastOutageReason
  });
  if (!outageStartedAt) {
    outageStartedAt = Date.now();
    ensureOutageAlertTimer();
  }
  if (!ENABLE_WWEB_FALLBACK) {
    return;
  }
  if (fallbackActive || fallbackTimer) return;
  console.log('[ENGINE] Baileys ficou indisponível. Iniciando countdown de 5 minutos para fallback.');
  fallbackTimer = setTimeout(() => {
    fallbackTimer = null;
    startFallback();
  }, FALLBACK_TIMEOUT_MS);
}

function startFallback() {
  if (fallbackActive) return;
  console.log('[ENGINE] Iniciando fallback com whatsapp-web.js');
  telemetry.increment('fallback_activations');
  telemetry.recordEvent({ event_type: 'fallback_started', source: 'engine', decision: 'fallback_enabled' });
  fallbackProcess = spawn('node', ['index.js'], {
    cwd: __dirname,
    env: { ...process.env, WWEB_FALLBACK: '1', BOT_PORT: '3001' },
    stdio: ['ignore', 'pipe', 'pipe']
  });
  fallbackActive = true;

  fallbackProcess.stdout.on('data', chunk => {
    process.stdout.write(`[WWEB-FALLBACK] ${chunk}`);
  });
  fallbackProcess.stderr.on('data', chunk => {
    process.stderr.write(`[WWEB-FALLBACK] ${chunk}`);
  });
  fallbackProcess.on('close', code => {
    console.log(`[ENGINE] Fallback wweb encerrou com código ${code}`);
    fallbackActive = false;
    fallbackProcess = null;
  });
}

function stopFallback() {
  if (fallbackProcess) {
    fallbackProcess.kill();
    fallbackProcess = null;
  }
  fallbackActive = false;
}

async function shutdown() {
  console.log('[ENGINE] Recebido sinal de desligamento. Finalizando tudo...');
  if (fallbackTimer) {
    clearTimeout(fallbackTimer);
    fallbackTimer = null;
  }
  stopFallback();
  await driver.stop();
  saveConversations();
  releaseInstanceLock();
  process.exit(0);
}

driver.on('status', (state, payload) => {
  console.log('[ENGINE] Baileys status:', state);
  if (state === 'open') {
    handleBaileysUp();
  } else if (state === 'logged_out') {
    // Sessão inválida no servidor; não subir fallback automaticamente.
    // A ação correta é novo pareamento (manual ou auto-repair explícito).
    console.warn('[ENGINE] Baileys retornou logged_out (401). Aguardando reparo da sessão, sem fallback automático.');
  } else if (state === 'close') {
    handleBaileysDown(payload);
  }
});

driver.on('error', error => {
  console.error('[ENGINE] Erro no Baileys', error.message);
  handleBaileysDown({ error });
});

process.on('uncaughtException', error => {
  console.error('[ENGINE] uncaughtException:', error?.stack || error?.message || error);
  handleBaileysDown({ error });
});

process.on('unhandledRejection', error => {
  console.error('[ENGINE] unhandledRejection:', error?.stack || error?.message || error);
  handleBaileysDown({ error });
});

process.on('SIGINT', shutdown);
process.on('SIGTERM', shutdown);
process.on('exit', releaseInstanceLock);

app.listen(PORT, () => {
  console.log(`[API] WhatsApp Bot API running on port ${PORT}`);
});

(async () => {
  try {
    if (!acquireInstanceLock()) {
      process.exit(1);
    }
    loadConversations();
    console.log('[ENGINE] Iniciando driver Baileys');
    await driver.start();
    console.log('[ENGINE] Baileys iniciado com sucesso');
  } catch (error) {
    console.error('[ENGINE] Falha ao iniciar Baileys:', error.message);
    handleBaileysDown();
  }
})();
