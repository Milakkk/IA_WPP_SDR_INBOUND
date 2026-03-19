const path = require('path');
const fs = require('fs');
const { EventEmitter } = require('events');
const pino = require('pino');
const {
  default: makeWASocket,
  useMultiFileAuthState,
  fetchLatestBaileysVersion,
  DisconnectReason,
  downloadMediaMessage,
  Browsers
} = require('@whiskeysockets/baileys');
const common = require('./common');
const qrcode = require('qrcode-terminal');
const telemetry = require('./telemetry');

const {
  delay,
  forwardToAI,
  transcribeAudio,
  describeImage,
  addToHistory,
  setPendingMessage,
  clearPendingMessage,
  getHistoryMessageCount,
  markContactInClientBase,
  isContactInClientBase,
  isContactInDenyList,
  addContactToDenyList,
  removeContactFromDenyList,
  canUseResetCommand,
  resetLocalConversation,
  resetContactInAI,
  onlyDigits,
  canonicalPhone,
  isAllowed,
  scheduleStartupGreetings,
  isLikelyUnavailableReply,
  notifyEmergencyOnSlack
} = common;

const WAIT_INACTIVITY_MS = 6000;
const FALLBACK_WAIT_MS = 2000;
const RUNTIME_STATE_FILE = path.join(__dirname, 'baileys-runtime-state.json');
const MAX_TRACKED_MESSAGE_IDS = 3000;
const MAX_TRACKED_OUTBOUND_IDS = 2000;
const MAX_FLUSH_RETRIES = 6;
const ENABLE_HISTORY_SYNC = String(process.env.BAILEYS_SYNC_FULL_HISTORY || 'true').toLowerCase() !== 'false';
const CONNECT_TIMEOUT_MS = Number(process.env.BAILEYS_CONNECT_TIMEOUT_MS || 60000);
const KEEP_ALIVE_INTERVAL_MS = Number(process.env.BAILEYS_KEEPALIVE_INTERVAL_MS || 25000);
const DEFAULT_QUERY_TIMEOUT_MS = Number(process.env.BAILEYS_DEFAULT_QUERY_TIMEOUT_MS || 30000);
const RECONNECT_BASE_MS = Math.max(1000, Number(process.env.BAILEYS_RECONNECT_BASE_MS || 5000));
const RECONNECT_MAX_MS = Math.max(RECONNECT_BASE_MS, Number(process.env.BAILEYS_RECONNECT_MAX_MS || 120000));
const RECONNECT_JITTER_MS = Math.max(0, Number(process.env.BAILEYS_RECONNECT_JITTER_MS || 2000));
const CONNECTING_STALL_MS = Math.max(CONNECT_TIMEOUT_MS + 15000, Number(process.env.BAILEYS_CONNECTING_STALL_MS || 90000));
const WATCHDOG_TICK_MS = Math.max(5000, Number(process.env.BAILEYS_WATCHDOG_TICK_MS || 10000));
const SESSION_REPAIR_WINDOW_MS = Math.max(30000, Number(process.env.BAILEYS_SESSION_REPAIR_WINDOW_MS || 60000));
const SESSION_REPAIR_FAILURE_THRESHOLD = Math.max(3, Number(process.env.BAILEYS_SESSION_REPAIR_FAILURE_THRESHOLD || 5));
const SESSION_REPAIR_MAX_CYCLES = Math.max(2, Number(process.env.BAILEYS_SESSION_REPAIR_MAX_CYCLES || 3));
const SESSION_REPAIR_RELEASE_MS = Math.max(10000, Number(process.env.BAILEYS_SESSION_REPAIR_RELEASE_MS || 20000));
const DUPLICATE_REPLY_SUPPRESS_MS = Math.max(30000, Number(process.env.BAILEYS_DUPLICATE_REPLY_SUPPRESS_MS || 120000));

const logger = pino({
  level: process.env.LOG_LEVEL || 'warn',
  transport: {
    target: 'pino-pretty',
    options: { colorize: true, levelFirst: true }
  }
});

function extractTextFromMessage(message) {
  if (!message) return '';
  if (message.conversation) return message.conversation;
  if (message.extendedTextMessage?.text) return message.extendedTextMessage.text;
  if (message.imageMessage?.caption) return message.imageMessage.caption;
  if (message.listResponseMessage?.singleSelectReply?.selectedRowId) return message.listResponseMessage.singleSelectReply.selectedRowId;
  if (message.buttonsResponseMessage?.selectedButtonId) return message.buttonsResponseMessage.selectedButtonId;
  return '';
}

function uniqueTruthy(items) {
  return [...new Set((items || []).filter(Boolean))];
}

function sanitizeOutboundText(text) {
  const raw = String(text || '').trim();
  if (!raw) return '';
  const low = raw.toLowerCase();
  const blockedHints = [
    'stack',
    'traceback',
    'exception',
    'error:',
    'erro técnico',
    'sessionerror',
    'messagecountererror',
    'connection closed',
    'timeout',
    'falha de conexão'
  ];
  if (blockedHints.some(h => low.includes(h))) {
    return 'Perfeito, recebi sua mensagem. Ja estou validando e sigo com voce por aqui em instantes.';
  }
  return raw;
}

function extractKeyJidCandidates(key = {}) {
  const directCandidates = [
    key.remoteJid,
    key.remote_jid,
    key.participant,
    key.participantPn,
    key.participant_pn,
    key.senderPn,
    key.sender_pn,
    key.from,
    key.to
  ];
  const dynamicCandidates = [];
  for (const [field, value] of Object.entries(key || {})) {
    if (typeof value !== 'string') continue;
    const low = String(field || '').toLowerCase();
    if (low.includes('jid') || low.includes('participant') || low.includes('sender') || low.includes('recipient') || low.endsWith('_pn') || low.endsWith('pn')) {
      dynamicCandidates.push(value);
    }
  }
  return uniqueTruthy([...directCandidates, ...dynamicCandidates]);
}

function extractSenderDigitsFromMessageKey(key = {}) {
  const candidates = extractKeyJidCandidates(key);
  for (const candidate of candidates) {
    const canonical = canonicalPhone(candidate);
    if (canonical && canonical.startsWith('55')) {
      return canonical;
    }
  }
  for (const candidate of candidates) {
    const digits = canonicalPhone(candidate) || onlyDigits(candidate);
    if (digits) return digits;
  }
  return '';
}

function pickBestSenderJid(candidates = []) {
  const normalized = uniqueTruthy(candidates);
  if (!normalized.length) return '';

  for (const candidate of normalized) {
    const canonical = canonicalPhone(candidate);
    if (canonical && canonical.startsWith('55')) {
      return candidate;
    }
  }

  for (const candidate of normalized) {
    const digits = onlyDigits(candidate);
    if (digits && digits.startsWith('55') && digits.length >= 12 && digits.length <= 14) {
      return candidate;
    }
  }

  return normalized[0];
}

function summarizeConnectionUpdate(update = {}) {
  const statusCode = Number(update?.lastDisconnect?.error?.output?.statusCode || 0);
  const message = String(update?.lastDisconnect?.error?.message || '').trim();
  return {
    connection: update?.connection || null,
    receivedPendingNotifications: update?.receivedPendingNotifications === true,
    hasQr: Boolean(update?.qr),
    lastDisconnectStatus: statusCode || null,
    lastDisconnectMessage: message ? message.slice(0, 180) : null
  };
}

function redactErrorMessage(message) {
  const raw = String(message || '').trim();
  if (!raw) return '';
  return raw
    .replace(/Bearer\s+[A-Za-z0-9._-]+/gi, 'Bearer [REDACTED]')
    .replace(/token[=:]\s*[A-Za-z0-9._-]+/gi, 'token=[REDACTED]')
    .slice(0, 220);
}

class BaileysDriver extends EventEmitter {
  constructor() {
    super();
    this.authDir = path.join(__dirname, 'auth_baileys');
    this.socket = null;
    this.sessions = new Map();
    this.readyPromise = null;
    this.readyResolve = null;
    this.reconnectAttempts = 0;
    this.reconnectTimer = null;
    this.connectingSinceMs = 0;
    this.watchdogTimer = null;
    this.isConnecting = false;
    this.isReady = false;
    this.isShuttingDown = false;
    this.connectionState = 'init';
    this.lastOpenAt = 0;
    this.receivedPendingNotifications = false;
    this.minStableMs = Number(process.env.BAILEYS_MIN_STABLE_MS || 12000);
    this.lastKnownOnlineAtMs = 0;
    this.processedMessageIds = new Map();
    this.outboundRetryQueue = [];
    this.outboundDraining = false;
    this.botOutboundMessageIds = new Map();
    this.chatJidToDigits = new Map();
    this.manualLockedChatJids = new Map();
    this.sessionRepairState = new Map();
    this.suppressedAutoReplyChats = new Map();
    this.historySyncMessageCount = 0;
    this.historySyncEventCount = 0;
    this.sessionFailureCount = 0;
    this.decryptFailureCount = 0;
    this.lastErrorCategory = null;
    this.lastErrorReason = null;
    this._loadRuntimeState();
  }

  _isAutoRepairEnabled() {
    const raw = String(process.env.BAILEYS_AUTO_REPAIR ?? 'true').toLowerCase();
    return raw === 'true' || raw === '1' || raw === 'yes';
  }

  async start() {
    if (this.readyPromise) {
      return this.readyPromise;
    }
    this.isShuttingDown = false;
    this._startWatchdog();
    this._resetReadyPromise();
    this._connect().catch(error => this.emit('error', error));
    return this.readyPromise;
  }

  _resetReadyPromise() {
    this.isReady = false;
    this.readyPromise = new Promise(resolve => {
      this.readyResolve = resolve;
    });
  }

  async stop() {
    this.isShuttingDown = true;
    this.isConnecting = false;
    this.lastKnownOnlineAtMs = Date.now();
    this._saveRuntimeState();
    if (this.watchdogTimer) {
      clearInterval(this.watchdogTimer);
      this.watchdogTimer = null;
    }
    if (this.reconnectTimer) {
      clearTimeout(this.reconnectTimer);
      this.reconnectTimer = null;
    }
    if (this.socket) {
      // Importante: não fazer logout no shutdown normal.
      // Logout invalida a sessão no WhatsApp e força novo QR no próximo start.
      this.socket.end();
    }
  }

  _markChatManuallyLocked(chatJid) {
    if (!chatJid) return;
    this.manualLockedChatJids.set(chatJid, Date.now());
    if (this.manualLockedChatJids.size > 5000) {
      const oldestKey = this.manualLockedChatJids.keys().next().value;
      if (oldestKey) this.manualLockedChatJids.delete(oldestKey);
    }
  }

  _isChatManuallyLocked(chatJid) {
    if (!chatJid) return false;
    return this.manualLockedChatJids.has(chatJid);
  }

  registerManualLock(contactId, reason = 'manual_operator_reply', chatJid = '') {
    const digits = canonicalPhone(contactId) || onlyDigits(contactId);
    if (digits) {
      addContactToDenyList(digits, reason);
      console.log(`[BAILEYS][MANUAL] Contato bloqueado manualmente via API (${digits}) motivo=${reason}`);
    }
    if (chatJid) {
      this._markChatManuallyLocked(chatJid);
      if (digits) this.chatJidToDigits.set(chatJid, digits);
    }
  }

  _loadRuntimeState() {
    try {
      if (!fs.existsSync(RUNTIME_STATE_FILE)) return;
      const data = JSON.parse(fs.readFileSync(RUNTIME_STATE_FILE, 'utf8') || '{}');
      this.lastKnownOnlineAtMs = Number(data.lastKnownOnlineAtMs || 0);
      const ids = data.processedMessageIds || {};
      for (const [k, ts] of Object.entries(ids)) {
        this.processedMessageIds.set(k, Number(ts || 0));
      }
    } catch (error) {
      console.warn('[BAILEYS] Falha ao carregar runtime state:', error.message);
    }
  }

  _saveRuntimeState() {
    try {
      const sortedEntries = [...this.processedMessageIds.entries()]
        .sort((a, b) => (a[1] || 0) - (b[1] || 0))
        .slice(-MAX_TRACKED_MESSAGE_IDS);
      const processedMessageIds = Object.fromEntries(sortedEntries);
      const payload = {
        lastKnownOnlineAtMs: this.lastKnownOnlineAtMs,
        processedMessageIds
      };
      fs.writeFileSync(RUNTIME_STATE_FILE, JSON.stringify(payload, null, 2), 'utf8');
    } catch (error) {
      console.warn('[BAILEYS] Falha ao salvar runtime state:', error.message);
    }
  }

  _getMessageTimestampMs(msg) {
    const raw = msg?.messageTimestamp;
    if (raw === undefined || raw === null) return 0;
    const numeric = Number(raw);
    if (!Number.isFinite(numeric) || numeric <= 0) return 0;
    if (numeric < 10000000000) return numeric * 1000;
    return numeric;
  }

  _hasProcessedMessage(msgId) {
    if (!msgId) return false;
    return this.processedMessageIds.has(msgId);
  }

  _markMessageProcessed(msgId, tsMs) {
    if (!msgId) return;
    this.processedMessageIds.set(msgId, tsMs || Date.now());
    if (this.processedMessageIds.size > MAX_TRACKED_MESSAGE_IDS) {
      const sorted = [...this.processedMessageIds.entries()].sort((a, b) => (a[1] || 0) - (b[1] || 0));
      const toDelete = sorted.slice(0, this.processedMessageIds.size - MAX_TRACKED_MESSAGE_IDS);
      for (const [key] of toDelete) this.processedMessageIds.delete(key);
    }
  }

  _trackBotOutboundMessage(sentPayload) {
    const msgId = sentPayload?.key?.id;
    if (!msgId) return;
    this.botOutboundMessageIds.set(msgId, Date.now());
    if (this.botOutboundMessageIds.size > MAX_TRACKED_OUTBOUND_IDS) {
      const sorted = [...this.botOutboundMessageIds.entries()].sort((a, b) => (a[1] || 0) - (b[1] || 0));
      const overflow = sorted.slice(0, this.botOutboundMessageIds.size - MAX_TRACKED_OUTBOUND_IDS);
      for (const [key] of overflow) this.botOutboundMessageIds.delete(key);
    }
  }

  _recordEvent(event) {
    return telemetry.recordEvent(event);
  }

  _getChatRepairState(chatJid) {
    const current = this.sessionRepairState.get(chatJid) || {
      failures: [],
      cycles: 0,
      inProgress: false,
      suppressedUntil: 0
    };
    this.sessionRepairState.set(chatJid, current);
    return current;
  }

  _isChatSuppressed(chatJid) {
    const suppressedUntil = Number(this.suppressedAutoReplyChats.get(chatJid) || 0);
    if (!suppressedUntil) return false;
    if (suppressedUntil <= Date.now()) {
      this.suppressedAutoReplyChats.delete(chatJid);
      return false;
    }
    return true;
  }

  _suppressChat(chatJid, reason, durationMs = SESSION_REPAIR_RELEASE_MS) {
    const until = Date.now() + durationMs;
    this.suppressedAutoReplyChats.set(chatJid, until);
    this._recordEvent({
      event_type: 'session_repair_suppressed_chat',
      jid: chatJid,
      source: 'baileys-driver',
      decision: 'suppress_chat',
      reason
    });
  }

  _clearProblematicChatSession(chatJid) {
    if (!chatJid) return;
    this.sessions.delete(chatJid);
    this.chatJidToDigits.delete(chatJid);
  }

  _shouldSuppressDuplicateReply(session, replyText) {
    const normalized = String(replyText || '').trim();
    if (!normalized) return false;
    const lastReply = String(session?.lastAssistantReply || '').trim();
    const lastReplyAt = Number(session?.lastAssistantReplyAt || 0);
    if (!lastReply || !lastReplyAt) return false;
    return normalized === lastReply && (Date.now() - lastReplyAt) <= DUPLICATE_REPLY_SUPPRESS_MS;
  }

  _registerDecryptFailure(chatJid, reason) {
    if (!chatJid) return;
    const state = this._getChatRepairState(chatJid);
    const now = Date.now();
    state.failures = state.failures.filter(ts => now - ts <= SESSION_REPAIR_WINDOW_MS);
    state.failures.push(now);
    if (state.failures.length >= SESSION_REPAIR_FAILURE_THRESHOLD) {
      this._recordEvent({
        event_type: 'decrypt_failure_burst',
        jid: chatJid,
        source: 'baileys-driver',
        decision: 'repair_candidate',
        reason
      });
      this._startSessionRepair(chatJid, reason);
    }
  }

  _startSessionRepair(chatJid, reason) {
    if (!chatJid) return;
    const state = this._getChatRepairState(chatJid);
    if (state.inProgress) return;
    state.cycles += 1;
    if (state.cycles > SESSION_REPAIR_MAX_CYCLES) {
      this._suppressChat(chatJid, `repair_limit:${reason}`, 10 * 60 * 1000);
      return;
    }
    state.inProgress = true;
    this._clearProblematicChatSession(chatJid);
    this._suppressChat(chatJid, `repair_started:${reason}`);
    this._recordEvent({
      event_type: 'session_repair_started',
      jid: chatJid,
      source: 'baileys-driver',
      decision: 'repair',
      reason
    });
    this._cleanupSocket();
    this.connectingSinceMs = 0;
    this.connectionState = 'close';
    this.lastOpenAt = 0;
    this._scheduleReconnect();
  }

  _releaseRecoveredChats() {
    const now = Date.now();
    for (const [chatJid, state] of this.sessionRepairState.entries()) {
      if (!state.inProgress) continue;
      state.inProgress = false;
      state.failures = [];
      state.suppressedUntil = now + SESSION_REPAIR_RELEASE_MS;
      this.suppressedAutoReplyChats.set(chatJid, state.suppressedUntil);
      this._recordEvent({
        event_type: 'session_repair_completed',
        jid: chatJid,
        source: 'baileys-driver',
        decision: 'release_after_stabilization',
        reason: 'connection_open'
      });
    }
  }

  _classifyOperationalError(errorOrMessage) {
    const message = String(errorOrMessage?.message || errorOrMessage || '').toLowerCase();
    if (!message) return 'unknown_failure';
    if (
      message.includes('bad mac') ||
      message.includes('no matching sessions') ||
      message.includes('failed to decrypt') ||
      message.includes('senderkey') ||
      message.includes('sessionerror') ||
      message.includes('messagecountererror')
    ) {
      return 'decrypt_failure';
    }
    if (
      message.includes('logged out') ||
      message.includes('restart required') ||
      message.includes('stream errored') ||
      message.includes('connection closed') ||
      message.includes('timed out') ||
      message.includes('connection failure') ||
      message.includes('socket hang up')
    ) {
      return 'transport_failure';
    }
    return 'processing_failure';
  }

  _noteOperationalError(errorOrMessage, context = {}) {
    const category = this._classifyOperationalError(errorOrMessage);
    const reason = redactErrorMessage(errorOrMessage?.message || errorOrMessage);
    this.lastErrorCategory = category;
    this.lastErrorReason = reason;
    telemetry.setLast({
      last_error_reason: reason || null,
      health_state: this.connectionState
    });
    if (category === 'decrypt_failure') {
      this.decryptFailureCount += 1;
      telemetry.increment('decrypt_failures');
      telemetry.setLast({ last_decrypt_failure_at: new Date().toISOString() });
    } else if (category === 'transport_failure') {
      this.sessionFailureCount += 1;
    }
    this._recordEvent({
      event_type: category,
      contact_id: context.contact_id || null,
      jid: context.jid || null,
      message_id: context.message_id || null,
      source: context.source || 'baileys-driver',
      decision: 'observe_only',
      reason
    });
    if (category === 'decrypt_failure' && context.jid) {
      this._registerDecryptFailure(context.jid, reason || 'decrypt_failure');
    }
    return category;
  }

  _isBotOutboundMessage(msgId) {
    if (!msgId) return false;
    return this.botOutboundMessageIds.has(msgId);
  }

  _enqueueOutboundRetry(payload) {
    this.outboundRetryQueue.push({
      jid: payload.jid,
      digits: payload.digits || '',
      message: sanitizeOutboundText(payload.message),
      attempts: Number(payload.attempts || 0),
      nextAttemptAt: Number(payload.nextAttemptAt || Date.now())
    });
    setTimeout(() => {
      this._drainOutboundQueue().catch(() => { });
    }, 800);
  }

  async _drainOutboundQueue() {
    if (this.outboundDraining) return;
    this.outboundDraining = true;
    try {
      while (this.outboundRetryQueue.length) {
        if (!this.isConnectionStable()) break;
        const now = Date.now();
        const current = this.outboundRetryQueue[0];
        if (current.nextAttemptAt > now) break;
        this.outboundRetryQueue.shift();
        try {
          if (!this.socket) throw new Error('Baileys socket indisponivel');
          const sent = await this.socket.sendMessage(current.jid, { text: current.message }, { sendSeen: false });
          this._trackBotOutboundMessage(sent);
          if (current.digits) addToHistory(current.digits, 'assistant', current.message);
        } catch (error) {
          current.attempts += 1;
          if (current.attempts <= 8) {
            current.nextAttemptAt = Date.now() + Math.min(2000 * current.attempts, 15000);
            this.outboundRetryQueue.push(current);
          } else {
            console.warn('[BAILEYS] Descartando mensagem após muitas tentativas:', current.jid);
          }
        }
      }
    } finally {
      this.outboundDraining = false;
    }
  }

  async sendMessageToPhone(phone, message) {
    const digits = canonicalPhone(phone) || onlyDigits(phone);
    if (!digits) {
      throw new Error('Telefone invalido');
    }

    const jid = `${digits}@s.whatsapp.net`;
    const safeMessage = sanitizeOutboundText(message);
    await this.waitUntilConnected(30000);

    let lastError = null;
    for (let attempt = 1; attempt <= 3; attempt++) {
      try {
        if (!this.socket) {
          throw new Error('Baileys socket indisponivel');
        }

        // Resolve o JID exato via onWhatsApp para evitar
        // "Cannot read properties of undefined (reading 'id')"
        // que ocorre quando o Baileys nao tem o contato no store interno.
        let resolvedJid = jid;
        try {
          const waResults = await this.socket.onWhatsApp(jid);
          if (waResults && waResults.length > 0 && waResults[0]?.exists) {
            resolvedJid = waResults[0].jid || jid;
            console.log(`[BAILEYS] JID verificado: ${resolvedJid}`);
          } else {
            // Tenta variante sem o 9 (numeros legados de 8 digitos)
            const jid8 = jid.replace(/^(55\d{2})9(\d{8}@)/, '$1$2');
            if (jid8 !== jid) {
              const wa8 = await this.socket.onWhatsApp(jid8).catch(() => []);
              if (wa8 && wa8.length > 0 && wa8[0]?.exists) {
                resolvedJid = wa8[0].jid || jid8;
                console.log(`[BAILEYS] JID verificado (variante 8d): ${resolvedJid}`);
              } else {
                console.warn(`[BAILEYS] Numero nao encontrado no WhatsApp: ${jid}. Tentando enviar assim mesmo.`);
              }
            } else {
              console.warn(`[BAILEYS] Numero nao verificado no WhatsApp: ${jid}. Tentando enviar assim mesmo.`);
            }
          }
        } catch (verifyErr) {
          console.warn(`[BAILEYS] Erro ao verificar JID ${jid}: ${verifyErr.message}. Usando JID original.`);
        }

        const sent = await this.socket.sendMessage(resolvedJid, { text: safeMessage }, { sendSeen: false });
        this._trackBotOutboundMessage(sent);
        return { jid: resolvedJid, digits };
      } catch (error) {
        lastError = error;
        const msg = String(error?.message || error || '');
        const transient =
          msg.includes('Connection Closed') ||
          msg.includes('Connection Failure') ||
          msg.includes('Timed Out') ||
          msg.includes('stream errored') ||
          msg.includes('connection not open') ||
          msg.includes('Baileys indisponivel') ||
          msg.includes('Cannot read properties of undefined') ||
          msg.includes('reading \'id\'') ||
          msg.includes('ECONNREFUSED') ||
          msg.includes('socket hang up');
        if (!transient || attempt === 3) {
          break;
        }
        console.warn(`[BAILEYS] sendMessage tentativa ${attempt} falhou (${msg}). Tentando novamente...`);
        await delay(1200 * attempt);
        await this.waitUntilConnected(12000).catch(() => { });
      }
    }

    this._enqueueOutboundRetry({ jid, digits, message: safeMessage, attempts: 3, nextAttemptAt: Date.now() + 2000 });
    this._drainOutboundQueue().catch(() => { });
    return { jid, digits, queued: true };
  }

  async waitUntilConnected(timeoutMs = 15000) {
    const start = Date.now();
    while (Date.now() - start < timeoutMs) {
      if (this.isConnectionStable()) {
        return;
      }
      await delay(250);
    }
    const health = this.getHealthSnapshot();
    throw new Error(`Baileys indisponivel no momento (health=${JSON.stringify(health)})`);
  }

  isConnectionStable() {
    if (!this.socket || this.connectionState !== 'open') return false;
    const openForMs = this.lastOpenAt ? (Date.now() - this.lastOpenAt) : 0;
    if (this.receivedPendingNotifications) {
      return openForMs >= this.minStableMs;
    }
    return openForMs >= this.minStableMs * 2;
  }

  getHealthSnapshot() {
    return {
      state: this.connectionState,
      isReady: this.isReady,
      receivedPendingNotifications: this.receivedPendingNotifications,
      openForMs: this.lastOpenAt ? (Date.now() - this.lastOpenAt) : 0,
      minStableMs: this.minStableMs,
      reconnectAttempts: this.reconnectAttempts,
      decryptFailureCount: this.decryptFailureCount,
      sessionFailureCount: this.sessionFailureCount,
      lastErrorCategory: this.lastErrorCategory,
      lastErrorReason: this.lastErrorReason
    };
  }

  async _connect() {
    if (this.isShuttingDown) return;
    if (this.isConnecting) return;
    this.isConnecting = true;
    this._cleanupSocket();
    try {
      const { state, saveCreds } = await useMultiFileAuthState(this.authDir);
      const { version } = await fetchLatestBaileysVersion();
      const browserProfile = ENABLE_HISTORY_SYNC ? Browsers.macOS('Desktop') : Browsers.windows('Chrome');
      this.socket = makeWASocket({
        logger,
        auth: state,
        version,
        // Mantém fingerprint estável e compatível com o host atual.
        browser: browserProfile,
        syncFullHistory: ENABLE_HISTORY_SYNC,
        shouldSyncHistoryMessage: () => ENABLE_HISTORY_SYNC,
        connectTimeoutMs: CONNECT_TIMEOUT_MS,
        keepAliveIntervalMs: KEEP_ALIVE_INTERVAL_MS,
        defaultQueryTimeoutMs: DEFAULT_QUERY_TIMEOUT_MS
      });

      this.socket.ev.on('creds.update', saveCreds);
      this.socket.ev.on('connection.update', update => {
        try {
          this.handleConnectionUpdate(update);
        } catch (error) {
          console.error('[BAILEYS] Erro em connection.update:', error?.stack || error?.message || error);
        }
      });
      this.socket.ev.on('messages.upsert', upsert => {
        Promise.resolve(this.handleMessages(upsert)).catch(error => {
          console.error('[BAILEYS] Erro em messages.upsert:', error?.stack || error?.message || error);
        });
      });
      this.socket.ev.on('messaging-history.set', payload => {
        try {
          this.handleHistorySet(payload);
        } catch (error) {
          console.error('[BAILEYS] Erro em messaging-history.set:', error?.stack || error?.message || error);
        }
      });
    } catch (error) {
      this._scheduleReconnect();
      throw error;
    } finally {
      this.isConnecting = false;
    }
  }

  _cleanupSocket() {
    if (this.socket) {
      try {
        this.socket.ev.removeAllListeners();
      } catch (e) {
        // ignore
      }
      try {
        this.socket.end();
      } catch (e) {
        // ignore
      }
      this.socket = null;
    }
  }

  _scheduleReconnect() {
    if (this.isShuttingDown) return;
    if (this.reconnectTimer) return;
    this.reconnectAttempts++;
    const expDelay = Math.min(RECONNECT_BASE_MS * (2 ** Math.max(0, this.reconnectAttempts - 1)), RECONNECT_MAX_MS);
    const jitter = RECONNECT_JITTER_MS > 0 ? Math.floor(Math.random() * RECONNECT_JITTER_MS) : 0;
    const reconnectDelayMs = expDelay + jitter;
    telemetry.increment('reconnects');
    this._recordEvent({
      event_type: 'reconnect_scheduled',
      source: 'baileys-driver',
      decision: 'reconnect',
      reason: `delay_ms=${reconnectDelayMs}`
    });
    console.log(`[BAILEYS] Tentando reconectar em ${reconnectDelayMs}ms (tentativa ${this.reconnectAttempts})`);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this._connect().catch(error => this.emit('error', error));
    }, reconnectDelayMs);
  }

  handleConnectionUpdate(update) {
    const { connection, lastDisconnect, qr } = update;
    console.log('[BAILEYS] connection.update:', summarizeConnectionUpdate(update));
    if (update && update.receivedPendingNotifications === true) {
      this.receivedPendingNotifications = true;
    }
    if (connection) {
      this.connectionState = connection;
    }

    if (qr) {
      console.log('[BAILEYS] QR code recebido. Escaneie com o WhatsApp.');
      qrcode.generate(qr, { small: true });
    }

    if (connection === 'open') {
      this.lastErrorCategory = null;
      this.lastErrorReason = null;
      this.connectingSinceMs = 0;
      this.lastOpenAt = Date.now();
      telemetry.setLast({
        health_state: 'open',
        last_error_reason: null
      });
      console.log('[BAILEYS] Conexão aberta com sucesso, client.info:', this.socket?.user || 'sem client.info');
      this.reconnectAttempts = 0;
      if (this.reconnectTimer) {
        clearTimeout(this.reconnectTimer);
        this.reconnectTimer = null;
      }
      if (!this.isReady && this.readyResolve) {
        this.isReady = true;
        this.readyResolve();
      }
      scheduleStartupGreetings(this.socket);
      this._releaseRecoveredChats();
      this._drainOutboundQueue().catch(error => {
        console.warn('[BAILEYS] Falha ao drenar fila de reenvio:', error.message);
      });
      this.emit('status', 'open', update);
    } else if (connection === 'connecting') {
      if (!this.connectingSinceMs) this.connectingSinceMs = Date.now();
      this.emit('status', 'connecting', update);
    } else if (connection === 'close') {
      if (this.isShuttingDown) {
        console.log('[BAILEYS] Fechamento durante shutdown. Ignorando reconnect.');
        return;
      }
      this.connectingSinceMs = 0;
      this.lastKnownOnlineAtMs = Date.now();
      this._saveRuntimeState();
      this.lastOpenAt = 0;
      this.receivedPendingNotifications = false;
      const statusCode = Number(lastDisconnect?.error?.output?.statusCode || 0);
      const reason = statusCode || lastDisconnect?.error?.message || 'sem detalhe';
      this._noteOperationalError(lastDisconnect?.error || String(reason), {
        source: 'connection.update'
      });
      const isLoggedOut = statusCode === DisconnectReason.loggedOut;
      if (statusCode === 428) {
        this._recordEvent({
          event_type: 'session_repair_started',
          source: 'baileys-driver',
          decision: 'reconnect_after_428',
          reason: 'Connection Terminated'
        });
      }
      console.warn('[BAILEYS] Conexão fechada:', reason);
      if (lastDisconnect?.error) {
        console.warn('[BAILEYS] lastDisconnect.error:', String(lastDisconnect.error?.message || lastDisconnect.error).slice(0, 220));
      }

      // 515 "Stream Errored (restart required)" é esperado após pareamento e requer nova conexão.
      if (isLoggedOut) {
        this.emit('status', 'logged_out', { update, lastDisconnect });
        // Evita loop infinito de 401; quando deslogado, a sessão já foi invalidada pelo servidor.
        // Mantemos os arquivos locais e aguardamos ação explícita de reparo.
        console.warn('[BAILEYS] Sessão marcada como deslogada (401).');
        console.warn('[BAILEYS] Login preservado no shutdown, mas esta sessão atual está inválida no servidor.');
        console.warn('[BAILEYS] Faça novo pareamento por QR (ou habilite BAILEYS_AUTO_REPAIR=true para reparo automático).');
        if (this._isAutoRepairEnabled()) {
          console.warn('[BAILEYS] Auto-repair habilitado. Limpando credenciais e tentando novo pareamento...');
          try {
            if (!fs.existsSync(this.authDir)) {
              fs.mkdirSync(this.authDir, { recursive: true });
            } else {
              const authEntries = fs.readdirSync(this.authDir);
              for (const entry of authEntries) {
                fs.rmSync(path.join(this.authDir, entry), { recursive: true, force: true });
              }
            }
          } catch (error) {
            console.warn('[BAILEYS] Falha ao limpar credenciais no auto-repair:', error.message);
          }
          this._scheduleReconnect();
        }
      } else {
        this.emit('status', 'close', { update, lastDisconnect });
        this._scheduleReconnect();
      }
    } else if (connection) {
      this.emit('status', connection, update);
    }
  }

  _startWatchdog() {
    if (this.watchdogTimer) return;
    this.watchdogTimer = setInterval(() => {
      try {
        this._runWatchdogTick();
      } catch (error) {
        console.warn('[BAILEYS][WATCHDOG] Erro no watchdog:', error?.message || error);
      }
    }, WATCHDOG_TICK_MS);
  }

  _runWatchdogTick() {
    if (this.isShuttingDown) return;
    if (this.connectionState === 'open') return;
    const now = Date.now();
    if (this.connectionState === 'connecting' && this.connectingSinceMs > 0) {
      const connectingForMs = now - this.connectingSinceMs;
      if (connectingForMs > CONNECTING_STALL_MS) {
        console.warn(`[BAILEYS][WATCHDOG] Estado connecting travado por ${connectingForMs}ms. Forçando reconexão.`);
        this._cleanupSocket();
        this.connectingSinceMs = 0;
        this._scheduleReconnect();
        return;
      }
    }
    if (this.connectionState !== 'open' && !this.reconnectTimer && !this.isConnecting) {
      console.warn('[BAILEYS][WATCHDOG] Baileys indisponível sem timer de reconexão. Reagendando reconnect.');
      this._scheduleReconnect();
    }
  }

  async handleMessages(upsert) {
    if (!upsert || !['notify', 'append'].includes(upsert.type)) return;
    for (const msg of upsert.messages) {
      await this.processMessage(msg);
    }
  }

  handleHistorySet(payload) {
    if (!ENABLE_HISTORY_SYNC) return;
    const messages = Array.isArray(payload?.messages) ? payload.messages : [];
    this.historySyncEventCount += 1;

    if (!messages.length) {
      console.log(`[BAILEYS][HISTORY] Evento #${this.historySyncEventCount} sem mensagens.`);
      return;
    }

    let imported = 0;
    for (const msg of messages) {
      if (this._ingestHistoryMessage(msg)) {
        imported += 1;
      }
    }

    this.historySyncMessageCount += imported;
    if (imported > 0) {
      console.log(`[BAILEYS][HISTORY] Evento #${this.historySyncEventCount}: importadas ${imported} mensagens (total=${this.historySyncMessageCount}).`);
    }
  }

  _ingestHistoryMessage(msg) {
    if (!msg || !msg.key || !msg.message) return false;

    const msgId = msg?.key?.id;
    const tsMs = this._getMessageTimestampMs(msg) || Date.now();
    if (this._hasProcessedMessage(msgId)) return false;

    const digits = extractSenderDigitsFromMessageKey(msg.key);
    if (!digits) return false;

    const text = extractTextFromMessage(msg.message);
    if (!text || !text.trim()) {
      this._markMessageProcessed(msgId, tsMs);
      return false;
    }

    addToHistory(digits, msg.key.fromMe ? 'assistant' : 'user', text.trim(), tsMs);
    this._markMessageProcessed(msgId, tsMs);
    return true;
  }

  async processMessage(msg) {
    if (!msg?.message) return;
    const msgId = msg?.key?.id;
    const msgTimestampMs = this._getMessageTimestampMs(msg);
    if (this._hasProcessedMessage(msgId)) return;
    const chatJid = msg?.key?.remoteJid || '';

    if (msg?.key?.fromMe) {
      const manualChatJid = chatJid;
      const mappedDigits = this.chatJidToDigits.get(manualChatJid) || '';
      const remoteDigits = canonicalPhone(manualChatJid);
      const ownDigits = (remoteDigits && remoteDigits.startsWith('55')) ? remoteDigits : mappedDigits;
      const isRecent = !msgTimestampMs || Math.abs(Date.now() - msgTimestampMs) <= (15 * 60 * 1000);
      const outboundText = String(extractTextFromMessage(msg.message) || '').trim();
      const hasManualPayload = Boolean(
        outboundText ||
        msg.message?.imageMessage ||
        msg.message?.videoMessage ||
        msg.message?.audioMessage ||
        msg.message?.documentMessage
      );
      if (msgId && this._isBotOutboundMessage(msgId)) {
        this._markMessageProcessed(msgId, msgTimestampMs);
        return;
      }
      if (!hasManualPayload) {
        this._markMessageProcessed(msgId, msgTimestampMs);
        this._recordEvent({
          event_type: 'message_ignored',
          jid: manualChatJid || null,
          message_id: msgId || null,
          source: 'baileys-driver',
          decision: 'ignore_fromme_without_payload',
          reason: 'fromMe sem payload legivel'
        });
        console.log(`[BAILEYS][MANUAL] Ignorando evento fromMe sem payload legivel (chat=${manualChatJid || 'N/A'}).`);
        return;
      }
      if (manualChatJid) {
        this._markChatManuallyLocked(manualChatJid);
      }
      if (ownDigits && isRecent) {
        addContactToDenyList(ownDigits, 'manual_operator_reply');
        telemetry.increment('manual_locks_applied');
        this._recordEvent({
          event_type: 'manual_lock_applied',
          contact_id: ownDigits,
          jid: manualChatJid || null,
          message_id: msgId || null,
          source: 'baileys-driver',
          decision: 'manual_lock',
          reason: 'manual_operator_reply'
        });
        if (manualChatJid) this.chatJidToDigits.set(manualChatJid, ownDigits);
        console.log(`[BAILEYS][MANUAL] Mensagem manual detectada; contato bloqueado (${ownDigits}) chat=${manualChatJid || 'N/A'}.`);
      } else if (manualChatJid && isRecent) {
        console.log(`[BAILEYS][MANUAL] Mensagem manual detectada; chat bloqueado sem dígitos canônicos (${manualChatJid}).`);
      }
      this._markMessageProcessed(msgId, msgTimestampMs);
      return;
    }

    if (this.lastKnownOnlineAtMs && msgTimestampMs && msgTimestampMs <= this.lastKnownOnlineAtMs) {
      this._markMessageProcessed(msgId, msgTimestampMs);
      return;
    }

    if (!chatJid || chatJid === 'status@broadcast') return;
    if (this._isChatSuppressed(chatJid)) {
      this._markMessageProcessed(msgId, msgTimestampMs);
      this._recordEvent({
        event_type: 'message_ignored',
        jid: chatJid,
        message_id: msgId || null,
        source: 'baileys-driver',
        decision: 'ignore_while_session_repair',
        reason: 'chat_suppressed_during_session_repair'
      });
      return;
    }
    if (this._isChatManuallyLocked(chatJid)) {
      this._markMessageProcessed(msgId, msgTimestampMs);
      console.log(`[BAILEYS][DENY] Chat bloqueado por intervenção manual (${chatJid}). Não vou responder automaticamente.`);
      return;
    }
    const msgType = Object.keys(msg.message || {})[0] || 'unknown';
    console.log('[BAILEYS][IN] chatJid:', chatJid, '| type:', msgType);

    const senderCandidates = uniqueTruthy([
      ...extractKeyJidCandidates(msg.key || {}),
      msg.message?.extendedTextMessage?.contextInfo?.participant,
      msg.message?.extendedTextMessage?.contextInfo?.participantPn,
      msg.message?.imageMessage?.contextInfo?.participant,
      msg.message?.imageMessage?.contextInfo?.participantPn,
      msg.message?.videoMessage?.contextInfo?.participant,
      msg.message?.videoMessage?.contextInfo?.participantPn
    ]);
    console.log('[BAILEYS][IN] senderCandidates:', senderCandidates);

    const allowedSenderCandidates = senderCandidates.filter(candidate => isAllowed(candidate));
    const allowedSenderJid = pickBestSenderJid(allowedSenderCandidates);
    if (!allowedSenderJid) {
      // Em algumas contas novas o chat vem como @lid; mostramos candidatos para facilitar ajuste da allowlist.
      console.log('[BAILEYS][ALLOW] Mensagem bloqueada. Candidatos de remetente:', senderCandidates);
      return;
    }
    console.log('[BAILEYS][ALLOW] Remetente permitido:', allowedSenderJid);
    const mappedDigits = canonicalPhone(allowedSenderJid) || canonicalPhone(chatJid) || onlyDigits(allowedSenderJid);
    if (mappedDigits) {
      this.chatJidToDigits.set(chatJid, mappedDigits);
    }

    let text = extractTextFromMessage(msg.message);
    if (msg.message.imageMessage) {
      const caption = String(msg.message.imageMessage.caption || '').trim();
      let description = '';
      try {
        const imageBuffer = await downloadMediaMessage(msg, 'image', { logger });
        if (imageBuffer) {
          description = await describeImage(
            imageBuffer.toString('base64'),
            msg.message.imageMessage.mimetype || 'image/jpeg',
            caption
          );
        }
      } catch (error) {
        console.log('[BAILEYS] Erro ao baixar/descrever imagem:', error.message);
      }
      const parts = [];
      if (caption) parts.push(`Legenda enviada pelo cliente: ${caption}`);
      if (description) {
        parts.push(`Descricao detalhada da imagem enviada pelo cliente: ${description}`);
      } else {
        parts.push('Cliente enviou uma imagem, mas nao foi possivel extrair a descricao automaticamente.');
      }
      text = parts.join('\n');
    } else if (!text && msg.message.audioMessage) {
      try {
        const buffer = await downloadMediaMessage(msg, 'audio', { logger });
        const audioBase64 = buffer.toString('base64');
        const transcription = await transcribeAudio(audioBase64, msg.message.audioMessage.mimetype);
        text = `[Áudio Transcrito]: ${transcription}`;
      } catch (error) {
        console.log('[BAILEYS] Erro ao baixar/transcrever áudio:', error.message);
        text = null;
      }
    }

    if (!text) {
      this._markMessageProcessed(msgId, msgTimestampMs);
      return;
    }
    this._markMessageProcessed(msgId, msgTimestampMs);
    telemetry.increment('messages_received');
    telemetry.setLast({ last_message_received_at: new Date().toISOString() });
    this._recordEvent({
      event_type: 'message_received',
      contact_id: mappedDigits || null,
      jid: chatJid,
      message_id: msgId || null,
      source: 'baileys-driver',
      decision: 'enqueue'
    });
    this.enqueueMessage(chatJid, text.trim(), allowedSenderJid);
  }

  enqueueMessage(chatJid, text, senderJid) {
    let session = this.sessions.get(chatJid);
    if (!session) {
      session = {
        buffer: [],
        timer: null,
        processing: false,
        lastMsgAt: 0,
        senderJid: null,
        contactDigits: '',
        retryCount: 0,
        lastAssistantReply: '',
        lastAssistantReplyAt: 0
      };
    }
    session.buffer.push(text);
    session.lastMsgAt = Date.now();
    session.senderJid = senderJid || chatJid;
    session.contactDigits = this.chatJidToDigits.get(chatJid)
      || canonicalPhone(session.senderJid)
      || canonicalPhone(chatJid)
      || onlyDigits(session.senderJid)
      || '';
    if (session.timer) {
      clearTimeout(session.timer);
    }
    session.timer = setTimeout(() => this.flushSession(chatJid), WAIT_INACTIVITY_MS);
    this.sessions.set(chatJid, session);
  }

  async flushSession(chatJid) {
    const session = this.sessions.get(chatJid);
    if (!session || session.processing) return;
    const merged = session.buffer.filter(Boolean).join('. ');
    session.buffer = [];
    session.processing = true;
    if (!merged) {
      session.processing = false;
      return;
    }

    const senderJid = session.senderJid || chatJid;
    const digits = session.contactDigits
      || this.chatJidToDigits.get(chatJid)
      || canonicalPhone(senderJid)
      || canonicalPhone(chatJid)
      || onlyDigits(senderJid);
    if (!digits) {
      console.log(`[BAILEYS][WARN] Sem identificador canônico para chat ${chatJid}. Ignorando resposta automática.`);
      session.retryCount = 0;
      session.processing = false;
      return;
    }
    if (this._isChatManuallyLocked(chatJid)) {
      telemetry.increment('messages_blocked_deny');
      this._recordEvent({
        event_type: 'message_blocked',
        contact_id: digits,
        jid: chatJid,
        source: 'baileys-driver',
        decision: 'manual_lock',
        reason: 'chat bloqueado manualmente'
      });
      console.log(`[BAILEYS][DENY] Chat bloqueado por intervenção manual (${chatJid}). Não vou responder automaticamente.`);
      session.retryCount = 0;
      session.processing = false;
      return;
    }
    const historyCountBefore = getHistoryMessageCount(digits);
    const inClientBase = isContactInClientBase(digits);
    const blockedByDenyList = isContactInDenyList(digits);
    const normalizedMsg = String(merged || '').trim().toLowerCase();
    const isResetCommand = ['!resetar', '/resetar', 'resetar'].includes(normalizedMsg);

    if (isResetCommand) {
      const replyJid = senderJid || chatJid;
      if (!canUseResetCommand(digits)) {
        const denyMsg = 'Comando indisponível para este número.';
        addToHistory(digits, 'user', merged);
        addToHistory(digits, 'assistant', denyMsg);
        if (!this.isConnectionStable() || !this.socket) {
          this._enqueueOutboundRetry({ jid: replyJid, digits, message: denyMsg, attempts: 0, nextAttemptAt: Date.now() + 1500 });
        } else {
          const sent = await this.socket.sendMessage(replyJid, { text: denyMsg }, { sendSeen: false });
          this._trackBotOutboundMessage(sent);
        }
        session.retryCount = 0;
        session.processing = false;
        return;
      }

      addToHistory(digits, 'user', merged);
      try {
        await resetContactInAI(digits);
      } catch (error) {
        console.warn('[BAILEYS][RESET] Falha ao resetar na IA:', error.message);
      }
      resetLocalConversation(digits);
      removeContactFromDenyList(digits);
      this.manualLockedChatJids.delete(chatJid);
      this.chatJidToDigits.delete(chatJid);
      this.sessions.delete(chatJid);

      const okMsg = 'Conversa resetada com sucesso. Pode continuar por aqui.';
      addToHistory(digits, 'assistant', okMsg);
      if (!this.isConnectionStable() || !this.socket) {
        this._enqueueOutboundRetry({ jid: replyJid, digits, message: okMsg, attempts: 0, nextAttemptAt: Date.now() + 1500 });
      } else {
        const sent = await this.socket.sendMessage(replyJid, { text: okMsg }, { sendSeen: false });
        this._trackBotOutboundMessage(sent);
      }
      console.log(`[BAILEYS][RESET] Reset executado para ${digits}`);
      session.retryCount = 0;
      session.processing = false;
      return;
    }

    addToHistory(digits, 'user', merged);

    if (blockedByDenyList) {
      telemetry.increment('messages_blocked_deny');
      this._recordEvent({
        event_type: 'message_blocked',
        contact_id: digits,
        jid: chatJid,
        source: 'baileys-driver',
        decision: 'denylist',
        reason: 'contato em deny list'
      });
      console.log(`[BAILEYS][DENY] Contato bloqueado por deny list (${digits}). Não vou responder automaticamente.`);
      session.retryCount = 0;
      session.processing = false;
      return;
    }

    if (!inClientBase) {
      markContactInClientBase(digits);
      if (historyCountBefore > 0) {
        console.log(`[BAILEYS][BASE] Contato ${digits} adicionado na base local (fora da deny list, com historico previo).`);
      } else {
        console.log(`[BAILEYS][BASE] Primeiro contato detectado (${digits}). Contato adicionado na base local de atendimento.`);
      }
    }
    setPendingMessage(digits, merged);

    try {
      const aiResult = await forwardToAI(merged, digits, { structured: true });
      const aiReply = typeof aiResult === 'string' ? aiResult : String(aiResult?.reply || '');
      const automation = (aiResult && typeof aiResult === 'object' && aiResult.automation && typeof aiResult.automation === 'object')
        ? aiResult.automation
        : null;
      clearPendingMessage(digits);
      if (isLikelyUnavailableReply(aiReply)) {
        console.warn(`[BAILEYS][SUPPRESS] Resposta suprimida para ${digits} por indisponibilidade detectada.`);
        telemetry.increment('messages_ignored');
        await notifyEmergencyOnSlack('auto_reply_suppressed', {
          contactId: digits,
          reason: 'Mensagem de indisponibilidade/erro detectada na resposta da IA',
          source: 'baileys-driver'
        });
        session.retryCount = 0;
        return;
      }
      const safeReply = sanitizeOutboundText(aiReply);
      const replyJid = senderJid || chatJid;
      if (safeReply) {
        if (this._shouldSuppressDuplicateReply(session, safeReply)) {
          this._recordEvent({
            event_type: 'message_ignored',
            contact_id: digits,
            jid: replyJid,
            source: 'baileys-driver',
            decision: 'suppress_duplicate_reply',
            reason: 'assistant_reply_duplicate'
          });
          session.retryCount = 0;
          return;
        }
        addToHistory(digits, 'assistant', safeReply);
        await delay(FALLBACK_WAIT_MS);
        if (!this.isConnectionStable() || !this.socket) {
          this._enqueueOutboundRetry({ jid: replyJid, digits, message: safeReply, attempts: 0, nextAttemptAt: Date.now() + 2000 });
        } else {
          const sent = await this.socket.sendMessage(replyJid, { text: safeReply }, { sendSeen: false });
          this._trackBotOutboundMessage(sent);
        }
        telemetry.increment('messages_responded');
        telemetry.setLast({ last_message_replied_at: new Date().toISOString() });
        this._recordEvent({
          event_type: 'message_replied',
          contact_id: digits,
          jid: replyJid,
          source: 'baileys-driver',
          decision: 'reply_sent'
        });
        session.lastAssistantReply = safeReply;
        session.lastAssistantReplyAt = Date.now();
      }
      if (automation?.add_to_denylist === true) {
        const reason = String(automation?.reason || 'automation_flag');
        addContactToDenyList(digits, reason);
        telemetry.increment('messages_blocked_deny');
        this._recordEvent({
          event_type: 'message_blocked',
          contact_id: digits,
          jid: replyJid,
          source: 'baileys-driver',
          decision: 'denylist',
          reason
        });
        console.log(`[BAILEYS][AUTOMATION] Contato ${digits} adicionado na denylist (motivo=${reason}).`);
      }
      session.retryCount = 0;
    } catch (error) {
      telemetry.increment('ai_failures');
      this._noteOperationalError(error, {
        contact_id: digits,
        jid: chatJid,
        source: 'flushSession'
      });
      console.log('[BAILEYS] Erro ao enviar resposta:', error.message, '| chatJid:', chatJid, '| senderJid:', senderJid);
      session.retryCount = Number(session.retryCount || 0) + 1;
      if (session.retryCount <= MAX_FLUSH_RETRIES) {
        // Reagenda a mesma mensagem do cliente para novo processamento quando o serviço normalizar.
        session.buffer.unshift(merged);
        const backoffMs = Math.min(2000 * session.retryCount, 15000);
        if (session.timer) clearTimeout(session.timer);
        session.timer = setTimeout(() => this.flushSession(chatJid), backoffMs);
      } else {
        clearPendingMessage(digits);
        await notifyEmergencyOnSlack('auto_reply_failed', {
          contactId: digits,
          reason: String(error?.message || 'Falha repetida ao processar resposta automática'),
          source: 'baileys-driver'
        });
        console.warn(`[BAILEYS][SUPPRESS] Sem resposta automática para ${digits} após falhas. Alerta enviado ao Slack.`);
      }
    } finally {
      session.processing = false;
      if (session.buffer.length > 0) {
        if (session.timer) clearTimeout(session.timer);
        session.timer = setTimeout(() => this.flushSession(chatJid), WAIT_INACTIVITY_MS);
      }
    }
  }
}

module.exports = BaileysDriver;
