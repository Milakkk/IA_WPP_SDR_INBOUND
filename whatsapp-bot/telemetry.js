const fs = require('fs');
const path = require('path');

const TELEMETRY_FILE = path.join(__dirname, 'exports', 'operational_report.json');

function nowIso() {
  return new Date().toISOString();
}

class TelemetryStore {
  constructor() {
    this.counters = {
      messages_received: 0,
      messages_responded: 0,
      messages_ignored: 0,
      messages_blocked_deny: 0,
      manual_locks_applied: 0,
      decrypt_failures: 0,
      reconnects: 0,
      restarts: 0,
      fallback_activations: 0,
      ai_failures: 0
    };
    this.last = {
      health_state: 'init',
      last_error_reason: null,
      last_event: null,
      last_message_received_at: null,
      last_message_replied_at: null,
      last_restart_at: null,
      last_decrypt_failure_at: null
    };
    this.events = [];
    this.maxEvents = 200;
    this._load();
  }

  _load() {
    try {
      if (!fs.existsSync(TELEMETRY_FILE)) return;
      const raw = JSON.parse(fs.readFileSync(TELEMETRY_FILE, 'utf8') || '{}');
      if (raw && typeof raw === 'object') {
        this.counters = { ...this.counters, ...(raw.counters || {}) };
        this.last = { ...this.last, ...(raw.last || {}) };
        this.events = Array.isArray(raw.events) ? raw.events.slice(-this.maxEvents) : [];
      }
    } catch (error) {
      console.warn('[TELEMETRY] Falha ao carregar relatório operacional:', error.message);
    }
  }

  _save() {
    try {
      fs.mkdirSync(path.dirname(TELEMETRY_FILE), { recursive: true });
      fs.writeFileSync(
        TELEMETRY_FILE,
        JSON.stringify({
          generated_at: nowIso(),
          counters: this.counters,
          last: this.last,
          events: this.events.slice(-this.maxEvents)
        }, null, 2),
        'utf8'
      );
    } catch (error) {
      console.warn('[TELEMETRY] Falha ao salvar relatório operacional:', error.message);
    }
  }

  increment(counterName, value = 1) {
    const current = Number(this.counters[counterName] || 0);
    this.counters[counterName] = current + value;
    this._save();
  }

  setLast(patch) {
    this.last = { ...this.last, ...patch };
    this._save();
  }

  recordEvent(event) {
    const entry = {
      timestamp: nowIso(),
      event_type: String(event?.event_type || 'unknown'),
      contact_id: event?.contact_id || null,
      jid: event?.jid || null,
      message_id: event?.message_id || null,
      source: event?.source || 'whatsapp-bot',
      decision: event?.decision || null,
      reason: event?.reason || null,
      details: event?.details || null
    };
    this.events.push(entry);
    if (this.events.length > this.maxEvents) {
      this.events = this.events.slice(-this.maxEvents);
    }
    this.last.last_event = entry;
    this._save();
    return entry;
  }

  snapshot(extra = {}) {
    return {
      counters: { ...this.counters },
      last: { ...this.last },
      events: this.events.slice(-50),
      ...extra
    };
  }
}

module.exports = new TelemetryStore();
