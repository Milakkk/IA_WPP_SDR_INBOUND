const fs = require('fs');
const path = require('path');
const { MessageMedia } = require('whatsapp-web.js');
const { getSellerById } = require('./salesRouter');
let googleapisAvailable = false;
let google;
try {
  ({ google } = require('googleapis'));
  googleapisAvailable = true;
} catch (_) {
  googleapisAvailable = false;
}

// Carrega configuração externa
const CONFIG_PATH = path.join(__dirname, 'scheduling.config.json');
let fileConfig = { enabled: false, provider: 'ics', timezone: 'America/Sao_Paulo', defaultDurationMinutes: 30 };
try {
  const raw = fs.readFileSync(CONFIG_PATH, 'utf-8');
  fileConfig = JSON.parse(raw);
} catch (_) {
  // mantém defaults se arquivo não existir
}

const ENABLE_SCHEDULING = String(process.env.ENABLE_SCHEDULING || '').toLowerCase() === 'true';
const TIMEZONE = process.env.SCHEDULER_TIMEZONE || fileConfig.timezone || 'America/Sao_Paulo';
const DEFAULT_DURATION = Number(process.env.SCHEDULER_DEFAULT_MIN || fileConfig.defaultDurationMinutes || 30);
const PROVIDER = (process.env.SCHEDULER_PROVIDER || fileConfig.provider || 'ics').toLowerCase();
const GCAL_ID = process.env.GOOGLE_CALENDAR_ID || 'primary';
const GCAL_CLIENT_ID = process.env.GOOGLE_CLIENT_ID || '';
const GCAL_CLIENT_SECRET = process.env.GOOGLE_CLIENT_SECRET || '';
const GCAL_REDIRECT_URI = process.env.GOOGLE_REDIRECT_URI || 'http://localhost';
const GCAL_TOKEN_PATH = path.join(__dirname, 'google_token.json');

function isEnabled() {
  return ENABLE_SCHEDULING || Boolean(fileConfig.enabled);
}

// Formato esperado:
// "agendar: Título | AAAA-MM-DD | HH:MM | duracao_min | descrição(opcional)"
function parseCommand(text) {
  const t = text.trim();
  if (!/^agendar\s*:/i.test(t)) return null;
  const payload = t.replace(/^agendar\s*:/i, '').trim();
  const parts = payload.split(/\|/).map((p) => p.trim());
  if (parts.length < 4) return null;
  const [title, dateStr, timeStr, durationStr, description] = parts;
  const durationMin = Number(durationStr) || DEFAULT_DURATION;
  if (!/\d{4}-\d{2}-\d{2}/.test(dateStr) || !/\d{2}:\d{2}/.test(timeStr)) return null;

  return { title, dateStr, timeStr, durationMin, description: description || '' };
}

function toIcsDate(date) {
  // Formato ICS UTC: YYYYMMDDTHHMMSSZ
  const iso = date.toISOString();
  return iso.replace(/[-:]/g, '').replace(/\.\d{3}Z$/, 'Z').replace(/Z$/, 'Z').replace(/\..*Z$/, 'Z').slice(0, 15) + 'Z';
}

function createIcsFile({ title, description, startDate, endDate, tz }) {
  const uid = `sched-${Date.now()}@wpp-bot`;
  const dtstamp = toIcsDate(new Date());
  const dtstart = toIcsDate(startDate);
  const dtend = toIcsDate(endDate);
  const cal = [
    'BEGIN:VCALENDAR',
    'VERSION:2.0',
    'PRODID:-//IA_WPP_SDR//Scheduler//PT-BR',
    'CALSCALE:GREGORIAN',
    'BEGIN:VEVENT',
    `UID:${uid}`,
    `DTSTAMP:${dtstamp}`,
    `DTSTART:${dtstart}`,
    `DTEND:${dtend}`,
    `SUMMARY:${title}`,
    `DESCRIPTION:${description || ''}`,
    'END:VEVENT',
    'END:VCALENDAR',
    '',
  ].join('\r\n');

  const outDir = path.join(__dirname, 'scheduled');
  if (!fs.existsSync(outDir)) fs.mkdirSync(outDir);
  const safeTitle = title.replace(/[^a-z0-9-_]+/gi, '_').slice(0, 40) || 'evento';
  const filename = `${safeTitle}-${Date.now()}.ics`;
  const filePath = path.join(outDir, filename);
  fs.writeFileSync(filePath, cal, 'utf-8');
  return filePath;
}

function getOAuth2Client() {
  if (!GCAL_CLIENT_ID || !GCAL_CLIENT_SECRET) return null;
  if (!googleapisAvailable) return null;
  const oauth2Client = new google.auth.OAuth2(GCAL_CLIENT_ID, GCAL_CLIENT_SECRET, GCAL_REDIRECT_URI);
  if (fs.existsSync(GCAL_TOKEN_PATH)) {
    try {
      const token = JSON.parse(fs.readFileSync(GCAL_TOKEN_PATH, 'utf-8'));
      oauth2Client.setCredentials(token);
    } catch (_) {}
  }
  return oauth2Client;
}

async function createGoogleEvent({ title, description, startDate, endDate, timezone, calendarId }) {
  const oauth2Client = getOAuth2Client();
  if (!oauth2Client) {
    const hint = !googleapisAvailable
      ? 'Dependência googleapis ausente. Instale com: npm install googleapis'
      : (!GCAL_CLIENT_ID || !GCAL_CLIENT_SECRET)
        ? 'Variáveis GOOGLE_CLIENT_ID/GOOGLE_CLIENT_SECRET ausentes no .env.'
        : 'Falta token OAuth. Execute: node google-auth-init.js para obter o token.';
    throw new Error(`Google Calendar não configurado: ${hint}`);
  }

  const calendar = google.calendar({ version: 'v3', auth: oauth2Client });
  const event = {
    summary: title,
    description: description || '',
    start: { dateTime: startDate.toISOString(), timeZone: timezone },
    end: { dateTime: endDate.toISOString(), timeZone: timezone },
  };

  const res = await calendar.events.insert({ calendarId: calendarId || GCAL_ID, requestBody: event });
  return res.data; // contém htmlLink, id, etc.
}

const WORK_START = process.env.SCHEDULER_WORK_START || '09:00';
const WORK_END = process.env.SCHEDULER_WORK_END || '18:00';
const SLOT_STEP_MIN = Number(process.env.SCHEDULER_SLOT_STEP_MIN || 30);
const SLOT_MAX_OPTIONS = Number(process.env.SCHEDULER_SLOT_MAX_OPTIONS || 6);

function parseHM(hm) {
  const [h, m] = String(hm).split(':').map(Number);
  return { h: h || 0, m: m || 0 };
}

function overlaps(aStart, aEnd, bStart, bEnd) {
  return aStart < bEnd && bStart < aEnd; // overlap if intervals intersect
}

async function listAvailableSlots({ calendarId, dateStr, durationMin, timezone }) {
  const oauth2Client = getOAuth2Client();
  if (!oauth2Client || !googleapisAvailable) throw new Error('Google Calendar não configurado');
  const calendar = google.calendar({ version: 'v3', auth: oauth2Client });

  const [year, month, day] = dateStr.split('-').map(Number);
  const { h: startH, m: startM } = parseHM(WORK_START);
  const { h: endH, m: endM } = parseHM(WORK_END);
  const dayStart = new Date(year, month - 1, day, startH, startM, 0);
  const dayEnd = new Date(year, month - 1, day, endH, endM, 0);

  const fb = await calendar.freebusy.query({
    requestBody: {
      timeMin: dayStart.toISOString(),
      timeMax: dayEnd.toISOString(),
      items: [{ id: calendarId || GCAL_ID }],
      timeZone: timezone,
    },
  });
  const busy = fb.data.calendars?.[calendarId || GCAL_ID]?.busy || [];
  const slots = [];
  for (let t = dayStart.getTime(); t + durationMin * 60000 <= dayEnd.getTime(); t += SLOT_STEP_MIN * 60000) {
    const s = new Date(t);
    const e = new Date(t + durationMin * 60000);
    const isBusy = busy.some((b) => overlaps(s.getTime(), e.getTime(), new Date(b.start).getTime(), new Date(b.end).getTime()));
    if (!isBusy) slots.push({ start: s, end: e });
    if (slots.length >= SLOT_MAX_OPTIONS) break;
  }
  return slots;
}

async function handleScheduling(client, msg) {
  if (!isEnabled()) return false;
  const parsed = parseCommand(msg.body || '');
  if (!parsed) return false;

  const { title, dateStr, timeStr, durationMin, description } = parsed;

  // Constrói datas
  const [year, month, day] = dateStr.split('-').map(Number);
  const [hour, minute] = timeStr.split(':').map(Number);

  // Usa fuso local do servidor; ICS será UTC para compatibilidade
  const startLocal = new Date(year, month - 1, day, hour, minute, 0);
  const endLocal = new Date(startLocal.getTime() + durationMin * 60000);

  if (PROVIDER === 'google') {
    try {
      // Suporte opcional a vendedorId: "agendar: vendedorId | Título | AAAA-MM-DD | HH:MM | duracao | desc"
      let calendarId = null;
      const firstToken = String(msg.body || '').split('|')[0].replace(/^agendar\s*:/i, '').trim();
      const seller = getSellerById(firstToken);
      if (seller && seller.calendarId) calendarId = seller.calendarId;

      const data = await createGoogleEvent({
        title,
        description,
        startDate: startLocal,
        endDate: endLocal,
        timezone: TIMEZONE,
        calendarId,
      });
      const link = data.htmlLink || '';
      await msg.reply(`Reunião criada no Google Agenda: ${title}\nData: ${dateStr} ${timeStr}\nDuração: ${durationMin} min${link ? `\nLink: ${link}` : ''}`);
    } catch (err) {
      // Fallback: gera ICS
      const filePath = createIcsFile({ title, description, startDate: startLocal, endDate: endLocal, tz: TIMEZONE });
      try {
        const media = MessageMedia.fromFilePath(filePath);
        const caption = `Agendamento falhou no Google. Enviado .ics: ${title}\nData: ${dateStr} ${timeStr}\nDuração: ${durationMin} min`;
        await client.sendMessage(msg.from, media, { caption });
      } catch (_) {
        await msg.reply(`Tentativa no Google falhou: ${err.message}. Arquivo .ics salvo em: ${filePath}`);
      }
    }
  } else {
    // Provider padrão: ICS
    const filePath = createIcsFile({ title, description, startDate: startLocal, endDate: endLocal, tz: TIMEZONE });
    try {
      const media = MessageMedia.fromFilePath(filePath);
      const caption = `Reunião agendada: ${title}\nData: ${dateStr} ${timeStr}\nDuração: ${durationMin} min`;
      await client.sendMessage(msg.from, media, { caption });
    } catch (err) {
      await msg.reply(`Agendamento criado, mas falhou ao enviar arquivo (.ics). Caminho: ${filePath}`);
    }
  }

  return true; // mensagem foi tratada
}

// Comando: "horarios: vendedorId | AAAA-MM-DD | duracao_min"
async function handleListSlots(client, msg) {
  if (!isEnabled() || PROVIDER !== 'google') return false;
  const t = String(msg.body || '').trim();
  if (!/^horarios\s*:/i.test(t)) return false;
  const payload = t.replace(/^horarios\s*:/i, '').trim();
  const parts = payload.split(/\|/).map((p) => p.trim());
  if (parts.length < 3) {
    await msg.reply('Formato inválido. Use: horarios: vendedorId | AAAA-MM-DD | duracao_min');
    return true;
  }
  const [sellerId, dateStr, durationStr] = parts;
  const durationMin = Number(durationStr) || DEFAULT_DURATION;
  const seller = getSellerById(sellerId);
  if (!seller || !seller.calendarId) {
    await msg.reply('Vendedor inválido ou sem calendarId configurado.');
    return true;
  }
  try {
    const slots = await listAvailableSlots({ calendarId: seller.calendarId, dateStr, durationMin, timezone: TIMEZONE });
    if (!slots.length) {
      await msg.reply('Sem horários disponíveis nessa data dentro do horário comercial.');
      return true;
    }
    const fmt = (d) => `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`;
    const lines = slots.map((s, i) => `${i + 1}) ${fmt(s.start)} - ${fmt(s.end)}`);
    await msg.reply(`Horários disponíveis para ${seller.name} em ${dateStr} (${durationMin} min):\n${lines.join('\n')}\nPara agendar use: agendar: ${seller.id} | Título | ${dateStr} | HH:MM | ${durationMin}`);
  } catch (err) {
    await msg.reply(`Falha ao listar horários: ${err.message}`);
  }
  return true;
}

module.exports = { isEnabled, handleScheduling, handleListSlots };