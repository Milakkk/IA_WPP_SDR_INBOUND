const fs = require('fs');
const path = require('path');
const dotenv = require('dotenv');
const axios = require('axios');

const projectRoot = path.resolve(__dirname, '..');
const rootEnvPath = path.join(projectRoot, '.env');
const localEnvPath = path.resolve(process.cwd(), '.env');

if (fs.existsSync(rootEnvPath)) {
  dotenv.config({ path: rootEnvPath });
  console.log('[ENV] Carregando .env da raiz:', rootEnvPath);
} else if (fs.existsSync(localEnvPath)) {
  dotenv.config({ path: localEnvPath });
  console.log('[ENV] Carregando .env local:', localEnvPath);
} else {
  dotenv.config();
  console.log('[ENV] Usando .env padrão');
}

const configPath = path.join(projectRoot, 'config.json');
let CONFIG = {};
if (fs.existsSync(configPath)) {
  try {
    CONFIG = JSON.parse(fs.readFileSync(configPath, 'utf8'));
    console.log('[CONFIG] ✅ Carregando config.json unificado');
  } catch (e) {
    console.log('[CONFIG] ⚠️ Erro ao carregar config.json:', e.message);
  }
}

const AI_SERVICE_URL = CONFIG.ai_service?.url || process.env.AI_SERVICE_URL || 'http://127.0.0.1:8001';
const ALLOWED_CONTACTS_RAW = CONFIG.allowed_contacts || process.env.ALLOWED_CONTACTS || '';
const SLACK_BOT_TOKEN = process.env.SLACK_BOT_TOKEN || '';
const SLACK_ALERT_TARGET =
  process.env.BAILEYS_ALERT_SLACK_TARGET ||
  process.env.SLACK_EMERGENCY_TARGET ||
  'engineering@example.com';
const SLACK_ALERT_COOLDOWN_MS = Math.max(
  60000,
  Number(process.env.SLACK_EMERGENCY_COOLDOWN_SECONDS || 600) * 1000
);
const slackAlertDedup = new Map();

function onlyDigits(s) {
  const raw = String(s || '').trim();
  if (!raw) return '';

  // JIDs do WhatsApp podem vir como "5511999999999:47@s.whatsapp.net".
  // Nesse caso, removemos o sufixo ":device" para validar o número real.
  if (raw.includes('@')) {
    const beforeAt = raw.split('@')[0] || '';
    const withoutDevice = beforeAt.split(':')[0] || '';
    return withoutDevice.replace(/\D/g, '');
  }

  return raw.replace(/\D/g, '');
}

function unique(values) {
  return [...new Set(values)];
}

function normalizePhone(value) {
  let digits = onlyDigits(value);
  if (!digits) return '';

  if (!digits.startsWith('55')) {
    digits = `55${digits}`;
  }

  // 55 + DDD(2 ou 3) + numero(8 ou 9)
  if (digits.length < 12 || digits.length > 14) {
    return '';
  }

  return digits;
}

function canonicalPhone(value) {
  const normalized = normalizePhone(value);
  if (!normalized) return '';
  const body = normalized.slice(2);
  if (body.length < 10) return normalized;
  const ddd = body.slice(0, 2);
  let local = body.slice(2);
  if (local.length >= 9) {
    local = local.slice(0, 9);
  } else if (local.length === 8) {
    // Evita distorcer numeros de 8 digitos que ja iniciam com 9.
    if (!local.startsWith('9')) {
      local = `9${local}`;
    }
  }
  if (ddd.length === 2 && local.length === 9) {
    return `55${ddd}${local}`;
  }
  return normalized;
}

function expandAllowVariants(value) {
  const normalized = normalizePhone(value);
  if (!normalized) return [];

  const variants = new Set([normalized]);
  const body = normalized.slice(2);

  for (const dddLen of [2, 3]) {
    if (body.length === dddLen + 8) {
      const ddd = body.slice(0, dddLen);
      const local8 = body.slice(dddLen);
      variants.add(`55${ddd}${local8}`);
      variants.add(`55${ddd}9${local8}`);
    }

    if (body.length === dddLen + 9) {
      const ddd = body.slice(0, dddLen);
      const local9 = body.slice(dddLen);
      if (local9.startsWith('9')) {
        const local8 = local9.slice(1);
        variants.add(`55${ddd}${local8}`);
        variants.add(`55${ddd}9${local8}`);
      }
    }
  }

  return [...variants];
}

const ALLOWED_CONTACTS_INPUT = Array.isArray(ALLOWED_CONTACTS_RAW)
  ? ALLOWED_CONTACTS_RAW
  : String(ALLOWED_CONTACTS_RAW)
    .split(',')
    .map(s => s.trim())
    .filter(Boolean);

const ALLOWED_CONTACTS = unique(ALLOWED_CONTACTS_INPUT.map(normalizePhone).filter(Boolean));
const ALLOWED_CONTACTS_LOOKUP = new Set(ALLOWED_CONTACTS.flatMap(expandAllowVariants));
console.log('[INIT] ALLOWED_CONTACTS carregados:', ALLOWED_CONTACTS);
console.log('[INIT] Total de números na allowlist:', ALLOWED_CONTACTS.length);
console.log('[INIT] Variantes para comparacao:', ALLOWED_CONTACTS_LOOKUP.size);
console.log('[INIT] Fonte:', CONFIG.allowed_contacts ? 'config.json' : '.env');

const AUTO_GREETING_ON_READY = CONFIG.whatsapp?.auto_greeting_on_ready !== undefined
  ? CONFIG.whatsapp.auto_greeting_on_ready
  : String(process.env.AUTO_GREETING_ON_READY || 'false').toLowerCase() !== 'false';
const HISTORY_MAX_MESSAGES = Math.max(20, Number(process.env.HISTORY_MAX_MESSAGES || 200));
const EXPORTS_DIR = path.join(__dirname, 'exports');
const MANUAL_LOCK_FILE = path.join(EXPORTS_DIR, 'wa_numbers_manual_lock.txt');
const MANUAL_LOCK_META_FILE = path.join(EXPORTS_DIR, 'wa_numbers_manual_lock.meta.json');
const DENYLIST_EXCEPTIONS = new Set([
  canonicalPhone('+55 41 998589873') || '5541998589873'
]);
const RESET_ALLOWED_NUMBERS = new Set([
  canonicalPhone('+55 41 998589873') || '5541998589873'
]);
let DENYLIST_NUMBERS = new Set();
let DENYLIST_SOURCE = '';

const CONVERSATIONS_FILE = path.join(projectRoot, 'conversations.json');
const CLIENTS_STATE_FILE = path.join(projectRoot, 'conversations_state.json');
let conversationHistory = {};
const greeted = new Set();

function loadConversations() {
  reloadDenylistFromExports();
  try {
    if (fs.existsSync(CONVERSATIONS_FILE)) {
      const data = fs.readFileSync(CONVERSATIONS_FILE, 'utf8');
      conversationHistory = JSON.parse(data);
      console.log('[PERSIST] Conversas carregadas:', Object.keys(conversationHistory).length, 'contatos');
      return;
    }

    // Fallback para primeira execução/migração:
    // reaproveita histórico já salvo no conversations_state.json (ai-service).
    if (fs.existsSync(CLIENTS_STATE_FILE)) {
      const raw = JSON.parse(fs.readFileSync(CLIENTS_STATE_FILE, 'utf8') || '{}');
      const stateHistory = raw?.conversation_history || {};
      const migrated = {};
      for (const [contactIdRaw, msgs] of Object.entries(stateHistory)) {
        const key = canonicalPhone(contactIdRaw) || onlyDigits(contactIdRaw);
        if (!key || !Array.isArray(msgs)) continue;
        const mappedMessages = msgs
          .filter(m => m && typeof m === 'object')
          .map(m => ({
            role: String(m.role || '').trim(),
            message: String(m.message ?? m.content ?? '').trim(),
            timestamp: Number(m.timestamp || Date.now())
          }))
          .filter(m => m.role && m.message);
        if (!mappedMessages.length) continue;
        migrated[key] = {
          messages: mappedMessages.slice(-20),
          lastUpdate: Date.now(),
          pendingMessage: null,
          autoEligible: false
        };
      }
      conversationHistory = migrated;
      saveConversations();
      console.log('[PERSIST] Conversas migradas do conversations_state.json:', Object.keys(conversationHistory).length, 'contatos');
    }
  } catch (e) {
    console.log('[PERSIST] Erro ao carregar conversas:', e.message);
    conversationHistory = {};
  }
}

function saveConversations() {
  try {
    fs.writeFileSync(CONVERSATIONS_FILE, JSON.stringify(conversationHistory, null, 2), 'utf8');
  } catch (e) {
    console.log('[PERSIST] Erro ao salvar conversas:', e.message);
  }
}

function ensureConversation(contactId) {
  if (!conversationHistory[contactId]) {
    conversationHistory[contactId] = {
      messages: [],
      lastUpdate: Date.now(),
      pendingMessage: null,
      autoEligible: false
    };
  } else if (typeof conversationHistory[contactId].autoEligible !== 'boolean') {
    conversationHistory[contactId].autoEligible = false;
  }
}

function addToHistory(contactId, role, message, timestampInput = Date.now()) {
  ensureConversation(contactId);
  const timestamp = Number.isFinite(Number(timestampInput)) && Number(timestampInput) > 0
    ? Number(timestampInput)
    : Date.now();
  conversationHistory[contactId].messages.push({ role, message, timestamp });
  conversationHistory[contactId].lastUpdate = Date.now();
  if (conversationHistory[contactId].messages.length > HISTORY_MAX_MESSAGES) {
    conversationHistory[contactId].messages = conversationHistory[contactId].messages.slice(-HISTORY_MAX_MESSAGES);
  }
  saveConversations();
}

function setPendingMessage(contactId, message) {
  ensureConversation(contactId);
  conversationHistory[contactId].pendingMessage = message;
  saveConversations();
}

function clearPendingMessage(contactId) {
  if (conversationHistory[contactId]) {
    conversationHistory[contactId].pendingMessage = null;
    saveConversations();
  }
}

function getPendingMessage(contactId) {
  return conversationHistory[contactId]?.pendingMessage || null;
}

function getHistoryMessageCount(contactId) {
  const key = canonicalPhone(contactId) || onlyDigits(contactId);
  if (!key) return 0;
  const messages = conversationHistory[key]?.messages || [];
  return Array.isArray(messages) ? messages.length : 0;
}

function markContactInClientBase(contactId) {
  const key = canonicalPhone(contactId) || onlyDigits(contactId);
  if (!key) return;
  ensureConversation(key);
  conversationHistory[key].autoEligible = true;
  conversationHistory[key].lastUpdate = Date.now();
  saveConversations();
}

function isContactInClientBase(contactId) {
  const key = canonicalPhone(contactId) || onlyDigits(contactId);
  if (!key) return false;
  if (conversationHistory[key]?.autoEligible === true) return true;
  try {
    if (!fs.existsSync(CLIENTS_STATE_FILE)) return false;
    const raw = JSON.parse(fs.readFileSync(CLIENTS_STATE_FILE, 'utf8') || '{}');
    const sfMap = raw?.salesforce_leads_by_contact || {};
    const pdMap = raw?.pipedrive_deals_by_contact || {};
    if (sfMap[key] || sfMap[`${key}@c.us`]) return true;
    if (pdMap[key] || pdMap[`${key}@c.us`]) return true;
    return false;
  } catch (e) {
    console.log('[BASE] Erro ao ler base de clientes:', e.message);
    return false;
  }
}

function _loadLatestExportFilePath() {
  try {
    if (!fs.existsSync(EXPORTS_DIR)) return '';
    const files = fs.readdirSync(EXPORTS_DIR)
      .filter(name => /^wa_numbers_.*\.(json|txt)$/i.test(name))
      .filter(name => name !== path.basename(MANUAL_LOCK_FILE) && name !== path.basename(MANUAL_LOCK_META_FILE))
      .map(name => ({
        name,
        full: path.join(EXPORTS_DIR, name),
        mtime: fs.statSync(path.join(EXPORTS_DIR, name)).mtimeMs
      }))
      .sort((a, b) => b.mtime - a.mtime);
    return files[0]?.full || '';
  } catch (e) {
    console.log('[DENYLIST] Erro ao buscar arquivo de export:', e.message);
    return '';
  }
}

function _addDenyCandidate(raw, targetSet) {
  const canonical = canonicalPhone(raw) || normalizePhone(raw) || onlyDigits(raw);
  if (!canonical) return;
  const variants = expandAllowVariants(canonical);
  if (variants.length) {
    for (const v of variants) {
      const cv = canonicalPhone(v) || normalizePhone(v) || onlyDigits(v);
      if (cv) targetSet.add(cv);
    }
  } else {
    targetSet.add(canonical);
  }
}

function reloadDenylistFromExports() {
  const exportSet = new Set();
  const manualSet = new Set();
  const filePath = _loadLatestExportFilePath();
  if (filePath) {
    try {
      if (filePath.toLowerCase().endsWith('.json')) {
        const raw = JSON.parse(fs.readFileSync(filePath, 'utf8') || '{}');
        const phones = Array.isArray(raw?.phone_numbers) ? raw.phone_numbers : [];
        for (const entry of phones) {
          if (entry && typeof entry === 'object') {
            _addDenyCandidate(entry.normalized || entry.raw || '', exportSet);
          } else {
            _addDenyCandidate(entry, exportSet);
          }
        }
      } else {
        const lines = fs.readFileSync(filePath, 'utf8')
          .split(/\r?\n/)
          .map(x => x.trim())
          .filter(Boolean);
        for (const line of lines) _addDenyCandidate(line, exportSet);
      }
    } catch (e) {
      console.log('[DENYLIST] Erro ao carregar deny list de export:', e.message);
    }
  } else {
    console.log('[DENYLIST] Nenhum arquivo wa_numbers_*.json/txt (externo) encontrado em exports.');
  }

  try {
    if (fs.existsSync(MANUAL_LOCK_FILE)) {
      const lines = fs.readFileSync(MANUAL_LOCK_FILE, 'utf8')
        .split(/\r?\n/)
        .map(x => x.trim())
        .filter(Boolean);
      for (const line of lines) _addDenyCandidate(line, manualSet);
    }
  } catch (e) {
    console.log('[DENYLIST] Erro ao carregar deny list manual:', e.message);
  }

  for (const allowed of DENYLIST_EXCEPTIONS) {
    if (!allowed) continue;
    const variants = expandAllowVariants(allowed);
    for (const v of variants) {
      const cv = canonicalPhone(v) || normalizePhone(v) || onlyDigits(v);
      if (cv) exportSet.delete(cv);
    }
    exportSet.delete(allowed);
  }

  const nextSet = new Set([...exportSet, ...manualSet]);
  DENYLIST_NUMBERS = nextSet;
  DENYLIST_SOURCE = filePath || '(somente manual)';
  console.log(`[DENYLIST] Carregada: ${DENYLIST_NUMBERS.size} numeros (export=${exportSet.size}, manual=${manualSet.size}).`);
  console.log(`[DENYLIST] Excecoes liberadas: ${[...DENYLIST_EXCEPTIONS].filter(Boolean).join(', ')}`);
}

function addContactToDenyList(contactId, reason = 'manual_lock') {
  const key = canonicalPhone(contactId) || normalizePhone(contactId) || onlyDigits(contactId);
  if (!key) return false;
  try {
    if (!fs.existsSync(EXPORTS_DIR)) {
      fs.mkdirSync(EXPORTS_DIR, { recursive: true });
    }
    const currentSet = new Set();
    if (fs.existsSync(MANUAL_LOCK_FILE)) {
      const lines = fs.readFileSync(MANUAL_LOCK_FILE, 'utf8')
        .split(/\r?\n/)
        .map(x => x.trim())
        .filter(Boolean);
      for (const line of lines) {
        const normalized = canonicalPhone(line) || normalizePhone(line) || onlyDigits(line);
        if (normalized) currentSet.add(normalized);
      }
    }
    currentSet.add(key);
    const sorted = [...currentSet].sort();
    fs.writeFileSync(MANUAL_LOCK_FILE, `${sorted.join('\n')}\n`, 'utf8');

    let meta = {};
    if (fs.existsSync(MANUAL_LOCK_META_FILE)) {
      try {
        meta = JSON.parse(fs.readFileSync(MANUAL_LOCK_META_FILE, 'utf8') || '{}');
      } catch {
        meta = {};
      }
    }
    meta[key] = {
      reason: String(reason || 'manual_lock'),
      updated_at: new Date().toISOString()
    };
    fs.writeFileSync(MANUAL_LOCK_META_FILE, JSON.stringify(meta, null, 2), 'utf8');
    reloadDenylistFromExports();
    console.log(`[DENYLIST] Contato ${key} adicionado na denylist manual (motivo=${reason}).`);
    return true;
  } catch (e) {
    console.log('[DENYLIST] Erro ao adicionar contato na denylist manual:', e.message);
    return false;
  }
}

function removeContactFromDenyList(contactId) {
  const key = canonicalPhone(contactId) || normalizePhone(contactId) || onlyDigits(contactId);
  if (!key) return false;
  try {
    if (!fs.existsSync(MANUAL_LOCK_FILE)) {
      reloadDenylistFromExports();
      return true;
    }

    const currentSet = new Set();
    const lines = fs.readFileSync(MANUAL_LOCK_FILE, 'utf8')
      .split(/\r?\n/)
      .map(x => x.trim())
      .filter(Boolean);
    for (const line of lines) {
      const normalized = canonicalPhone(line) || normalizePhone(line) || onlyDigits(line);
      if (normalized && normalized !== key) currentSet.add(normalized);
    }

    const sorted = [...currentSet].sort();
    if (sorted.length) {
      fs.writeFileSync(MANUAL_LOCK_FILE, `${sorted.join('\n')}\n`, 'utf8');
    } else {
      fs.unlinkSync(MANUAL_LOCK_FILE);
    }

    let meta = {};
    if (fs.existsSync(MANUAL_LOCK_META_FILE)) {
      try {
        meta = JSON.parse(fs.readFileSync(MANUAL_LOCK_META_FILE, 'utf8') || '{}');
      } catch {
        meta = {};
      }
    }
    delete meta[key];
    if (Object.keys(meta).length) {
      fs.writeFileSync(MANUAL_LOCK_META_FILE, JSON.stringify(meta, null, 2), 'utf8');
    } else if (fs.existsSync(MANUAL_LOCK_META_FILE)) {
      fs.unlinkSync(MANUAL_LOCK_META_FILE);
    }

    reloadDenylistFromExports();
    console.log(`[DENYLIST] Contato ${key} removido da denylist manual.`);
    return true;
  } catch (e) {
    console.log('[DENYLIST] Erro ao remover contato da denylist manual:', e.message);
    return false;
  }
}

function isContactInDenyList(contactId) {
  const key = canonicalPhone(contactId) || normalizePhone(contactId) || onlyDigits(contactId);
  if (!key) return false;
  if (DENYLIST_NUMBERS.has(key)) return true;
  const variants = expandAllowVariants(key);
  for (const v of variants) {
    const cv = canonicalPhone(v) || normalizePhone(v) || onlyDigits(v);
    if (cv && DENYLIST_NUMBERS.has(cv)) return true;
  }
  return false;
}

function delay(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

async function sendHumanMessage(client, id, text) {
  const len = String(text || '').length;
  const base = 500;
  const perChar = 60;
  const max = 20000;
  const jitter = Math.floor(Math.random() * 500);
  try {
    const chat = await client.getChatById(id);
    await delay(Math.min(base + len * perChar + jitter, max));
    await client.sendMessage(id, text, { sendSeen: false });
  } catch (e) {
    await delay(Math.min(base + len * perChar + jitter, max));
    await client.sendMessage(id, text, { sendSeen: false });
  }
}

async function sendGreetings(client) {
  if (!ALLOWED_CONTACTS.length) return;
  for (const digits of ALLOWED_CONTACTS) {
    const id = `${digits}@c.us`;
    if (greeted.has(id)) continue;
    greeted.add(id);
    try {
      await sendHumanMessage(client, id, 'Oi! Sou a Íris, da Silicon. Tudo bem? Para te atender melhor, qual é seu nome, por favor?');
      await delay(800);
      await sendHumanMessage(client, id, 'Somos a Silicon: usinas fotovoltaicas, grow, iluminação esportiva e industrial, e geração distribuída (GD), sempre com suporte técnico próximo.');
      await delay(800);
      await sendHumanMessage(client, id, 'Posso te ajudar com um orçamento, informações objetivas ou agendar uma conversa com um de nossos consultores. O que você prefere?');
    } catch (e) {
      console.log('[GREETING] Erro ao enviar saudação para', id, e.message);
    }
  }
}

function scheduleStartupGreetings(client) {
  if (!AUTO_GREETING_ON_READY || !ALLOWED_CONTACTS.length) return;
  let attempts = 0;
  const maxAttempts = 5;
  const backoff = () => Math.min(2000 + attempts * 1000, 8000);
  const run = async () => {
    attempts++;
    try {
      await sendGreetings(client);
    } catch (e) {
      console.log('[GREETING] Tentativa de saudação falhou:', e.message);
    }
    if (attempts < maxAttempts) {
      setTimeout(run, backoff());
    }
  };
  setTimeout(run, backoff());
}

function isAllowed(from) {
  const digits = onlyDigits(from);
  console.log('[ALLOW] ✅ Allowlist desativada. Número permitido:', digits || from);
  return true;
}

function canUseResetCommand(contactId) {
  const key = canonicalPhone(contactId) || normalizePhone(contactId) || onlyDigits(contactId);
  if (!key) return false;
  if (RESET_ALLOWED_NUMBERS.has(key)) return true;
  const variants = expandAllowVariants(key);
  for (const v of variants) {
    const cv = canonicalPhone(v) || normalizePhone(v) || onlyDigits(v);
    if (cv && RESET_ALLOWED_NUMBERS.has(cv)) return true;
  }
  return false;
}

function resetLocalConversation(contactId) {
  const key = canonicalPhone(contactId) || normalizePhone(contactId) || onlyDigits(contactId);
  if (!key) return false;
  if (conversationHistory[key]) {
    delete conversationHistory[key];
    saveConversations();
  }
  return true;
}

async function resetContactInAI(contactId) {
  const url = `${AI_SERVICE_URL.replace(/\/$/, '')}/reset-contact`;
  const canonical = canonicalPhone(contactId) || onlyDigits(contactId);
  const payload = { contact_id: canonical };
  const res = await axios.post(url, payload, { timeout: 120000 });
  return res.data || {};
}

async function forwardToAI(message, fromDigits, options = {}) {
  const url = `${AI_SERVICE_URL.replace(/\/$/, '')}/reply`;
  const canonical = canonicalPhone(fromDigits) || onlyDigits(fromDigits);
  const payload = { message, from: canonical, contact_id: canonical };
  if (options && typeof options === 'object' && options.metadata && typeof options.metadata === 'object') {
    payload.metadata = options.metadata;
  }
  console.log('[FORWARD_TO_AI] Enviando para:', url, 'Payload:', JSON.stringify(payload));
  try {
    const res = await axios.post(url, payload, { timeout: 120000 });
    console.log('[FORWARD_TO_AI] Resposta recebida:', res.status, res.data?.reply?.substring(0, 100) || 'sem reply');
    const reply = res.data && res.data.reply ? res.data.reply : '';
    const automation = (res.data && typeof res.data === 'object' && res.data.automation && typeof res.data.automation === 'object')
      ? res.data.automation
      : null;
    if (options && typeof options === 'object' && options.structured === true) {
      return { reply, automation };
    }
    return reply;
  } catch (error) {
    console.error('[FORWARD_TO_AI] Erro:', error.message);
    if (error.response) {
      console.error('[FORWARD_TO_AI] Status:', error.response.status);
      console.error('[FORWARD_TO_AI] Data:', error.response.data);
    }
    throw error;
  }
}

async function transcribeAudio(audioB64, mime) {
  const url = `${AI_SERVICE_URL.replace(/\/$/, '')}/transcribe`;
  const payload = { audio_b64: audioB64, audio_mime: mime };
  const res = await axios.post(url, payload, { timeout: 60000 });
  return (res.data && res.data.text) ? res.data.text : '';
}

async function describeImage(imageB64, imageMime, caption = '') {
  const url = `${AI_SERVICE_URL.replace(/\/$/, '')}/describe-image`;
  const payload = {
    image_b64: imageB64,
    image_mime: imageMime || '',
    caption: caption || ''
  };
  const res = await axios.post(url, payload, { timeout: 120000 });
  return (res.data && res.data.description) ? String(res.data.description).trim() : '';
}

function isLikelyUnavailableReply(text) {
  const raw = String(text || '').trim();
  if (!raw) return true;
  const low = raw.toLowerCase();
  const signals = [
    'não estamos disponíveis no momento',
    'nao estamos disponiveis no momento',
    'responderemos assim que possível',
    'responderemos assim que possivel',
    'fora do horário',
    'fora do horario',
    'indisponível no momento',
    'indisponivel no momento',
    'erro técnico',
    'erro tecnico',
    'stack trace',
    'traceback',
    'sessionerror',
    'messagecountererror',
    'connection closed',
    'timed out',
    'read timeout',
    'failed to establish a new connection',
    'max retries exceeded'
  ];
  return signals.some(signal => low.includes(signal));
}

async function resolveSlackChannel(target, token) {
  if (!target || !token) return null;
  const sid = String(target).trim();
  if (!sid) return null;
  if (sid.startsWith('D')) return sid;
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
    const userId = lookupResp?.data?.user?.id;
    if (!userId) return null;
    const openResp = await axios.post(
      'https://slack.com/api/conversations.open',
      new URLSearchParams({ users: userId }).toString(),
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

async function notifyEmergencyOnSlack(eventType, details = {}) {
  const event = String(eventType || 'unknown_event');
  const now = Date.now();
  const contact = canonicalPhone(details.contactId) || onlyDigits(details.contactId) || 'unknown';
  const dedupKey = `${event}:${contact}`;
  const lastTs = Number(slackAlertDedup.get(dedupKey) || 0);
  if (now - lastTs < SLACK_ALERT_COOLDOWN_MS) {
    return false;
  }

  if (!SLACK_BOT_TOKEN || !SLACK_ALERT_TARGET) {
    console.warn('[SLACK_ALERT] Alerta não enviado: SLACK_BOT_TOKEN/ALVO ausentes.');
    return false;
  }

  slackAlertDedup.set(dedupKey, now);
  try {
    const channel = await resolveSlackChannel(SLACK_ALERT_TARGET, SLACK_BOT_TOKEN);
    if (!channel) {
      console.warn('[SLACK_ALERT] Falha ao resolver canal para', SLACK_ALERT_TARGET);
      return false;
    }
    const lines = [
      ':rotating_light: *Íris sem resposta automática*',
      `Evento: ${event}`,
      `Contato: ${contact}`,
      `Motivo: ${String(details.reason || 'indisponibilidade')}`,
      `Origem: ${String(details.source || 'whatsapp-bot')}`,
      `Timestamp: ${new Date(now).toISOString()}`,
      `Host: ${process.env.HOSTNAME || 'local'}`
    ];
    const resp = await axios.post(
      'https://slack.com/api/chat.postMessage',
      new URLSearchParams({ channel, text: lines.join('\n') }).toString(),
      {
        headers: {
          Authorization: `Bearer ${SLACK_BOT_TOKEN}`,
          'Content-Type': 'application/x-www-form-urlencoded'
        },
        timeout: 15000
      }
    );
    if (!resp?.data?.ok) {
      console.warn('[SLACK_ALERT] Slack retornou falha:', resp?.data || 'resposta inválida');
      slackAlertDedup.delete(dedupKey);
      return false;
    }
    console.log('[SLACK_ALERT] Alerta enviado para', SLACK_ALERT_TARGET, '| evento=', event, '| contato=', contact);
    return true;
  } catch (error) {
    slackAlertDedup.delete(dedupKey);
    console.warn('[SLACK_ALERT] Erro ao enviar alerta:', error?.response?.data || error?.message || error);
    return false;
  }
}

module.exports = {
  CONFIG,
  ALLOWED_CONTACTS,
  AUTO_GREETING_ON_READY,
  AI_SERVICE_URL,
  sendHumanMessage,
  sendGreetings,
  scheduleStartupGreetings,
  isAllowed,
  canUseResetCommand,
  resetLocalConversation,
  resetContactInAI,
  onlyDigits,
  canonicalPhone,
  delay,
  forwardToAI,
  transcribeAudio,
  addToHistory,
  setPendingMessage,
  clearPendingMessage,
  getPendingMessage,
  getHistoryMessageCount,
  markContactInClientBase,
  isContactInClientBase,
  isContactInDenyList,
  addContactToDenyList,
  removeContactFromDenyList,
  reloadDenylistFromExports,
  describeImage,
  isLikelyUnavailableReply,
  notifyEmergencyOnSlack,
  greeted,
  loadConversations,
  saveConversations,
  CONVERSATIONS_FILE,
  CLIENTS_STATE_FILE
};
