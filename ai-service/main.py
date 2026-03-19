import os
import time as time_module
import json
from typing import Optional, Dict, Any, List
import random
from datetime import datetime, timedelta, time
import sys
import unicodedata

from fastapi import FastAPI
from fastapi import HTTPException
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from pathlib import Path
import dateparser
from dateutil import tz

import scheduler as gcal_scheduler
import crm
import slack_notify
import re
from zoneinfo import ZoneInfo
import requests
import deepseek_client
import data_extractor
import action_analyzer
import conversation_persistence
import threading
import inbound_monitor

# Função para imprimir com segurança no Windows (trata emojis Unicode)
def safe_print(*args, **kwargs):
    """Imprime texto tratando erros de encoding Unicode no Windows"""
    try:
        # Tenta imprimir normalmente
        print(*args, **kwargs)
    except UnicodeEncodeError:
        # Se falhar, remove ou substitui caracteres Unicode problemáticos
        import re
        text = ' '.join(str(arg) for arg in args)
        # Remove emojis e outros caracteres Unicode problemáticos
        # Remove caracteres que não podem ser codificados em cp1252
        text = re.sub(r'[^\x00-\x7F]+', '[?]', text)
        print(text, **kwargs)

try:
    from openai import OpenAI
except Exception:
    OpenAI = None

load_dotenv(dotenv_path=str(Path(__file__).resolve().parents[1] / '.env'))

MODEL = os.getenv("MODEL", "gpt-4o-mini")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_ASSISTANT_ID = os.getenv("OPENAI_ASSISTANT_ID")
IMAGE_DESCRIPTION_MODEL = os.getenv("IMAGE_DESCRIPTION_MODEL", "gpt-5-mini")
REVIEWER_SLACK_USER_ID = os.getenv("REVIEWER_SLACK_USER_ID", "SLACK_USER_REVIEW")
OFFLINE_MODE = os.getenv("OFFLINE_MODE", "").lower() == "true"
AFTER_SALES_CONTACT_PHONE = os.getenv("AFTER_SALES_CONTACT_PHONE", "5511999999999")

app = FastAPI(title="IA WhatsApp SDR")

@app.on_event("startup")
async def startup_event():
    # Inicia monitor de leads inbound
    # Passa também o histórico para evitar mensagem inbound automática em contatos
    # que já iniciaram conversa no WhatsApp.
    inbound_monitor.init_monitor(salesforce_leads_by_contact, global_lock, conversation_history)

# Carrega system prompt
def _load_system_prompt() -> str:
    """Carrega o system prompt do arquivo assistant.system.txt"""
    prompt_path = Path(__file__).resolve().parent / "assistant.system.txt"
    try:
        with open(prompt_path, "r", encoding="utf-8") as f:
            prompt = f.read().strip()
            # Remove referências a tool calls que não existem mais
            prompt = prompt.replace("chame \"query_product_knowledge\"", "use as informações sobre produtos")
            prompt = prompt.replace("chame \"route_seller\"", "identifique o vendedor correto")
            return prompt
    except Exception as e:
        print(f"[ERROR] Erro ao carregar system prompt: {e}")
        return "Voce e Iris, uma SDR virtual que atende leads via WhatsApp."

# Carrega system prompt na inicialização
system_prompt = _load_system_prompt()
print(f"[INIT] System prompt carregado ({len(system_prompt)} caracteres)")

# Cliente OpenAI (apenas para transcrição)
client: Optional[OpenAI] = None
assistant_id: Optional[str] = None

# Histórico de conversa por contato (DeepSeek)
# Carrega estado persistido ao iniciar
loaded_state = conversation_persistence.load_conversation_state()
conversation_history: Dict[str, List[Dict[str, str]]] = loaded_state.get("conversation_history", {})  # contact_id -> [{"role": "...", "content": "..."}]
print(f"[INIT] Histórico de conversas carregado: {len(conversation_history)} conversas")

# Rastreamento de tool calls por contato (para validar fluxos)
tool_calls_by_contact: Dict[str, List[str]] = {}

# Estado das conversas/agend por contato
threads_by_contact: Dict[str, str] = {}  # contact_id -> thread_id
# Mapeamento de thread_id para contact_id (para tool calls)
contact_by_thread: Dict[str, str] = {}  # thread_id -> contact_id

# Estado por contato - Carrega estado persistido
first_greetings_done: Dict[str, bool] = {}
seller_by_contact: Dict[str, Dict[str, Any]] = loaded_state.get("seller_by_contact", {})  # contact_id -> seller (isolado por contato)
run_lock_by_contact: Dict[str, bool] = {}
salesforce_leads_by_contact: Dict[str, Dict[str, str]] = loaded_state.get("salesforce_leads_by_contact", {})
pipedrive_deals_by_contact: Dict[str, Dict[str, str]] = loaded_state.get("pipedrive_deals_by_contact", {})  # contact_id -> {"id": deal_id, "link": pipedrive_link}
lead_data_by_contact: Dict[str, Dict[str, Any]] = loaded_state.get("lead_data_by_contact", {})  # Dados extraídos por contato
rh_notifications_sent: Dict[str, bool] = {}
purchasing_notifications_sent: Dict[str, bool] = {}
offhours_followups_by_contact: Dict[str, Dict[str, Any]] = loaded_state.get("offhours_followups_by_contact", {})
name_validation_notifications_sent: Dict[str, bool] = {}

# Estado simples de agendamento por contato
scheduling_sessions: Dict[str, Dict[str, Any]] = loaded_state.get("scheduling_sessions", {})
# Armazena event_ids do Google Calendar por contato para permitir reagendamento
calendar_events_by_contact: Dict[str, str] = loaded_state.get("calendar_events_by_contact", {})  # contact_id -> event_id
# Estado de captura de lead por contato
lead_sessions: Dict[str, Dict[str, Any]] = {}
print(f"[INIT] Estado carregado: {len(lead_data_by_contact)} leads, {len(scheduling_sessions)} sessões de agendamento")
# Lock global para operações thread-safe em dicionários compartilhados
global_lock = threading.Lock()

BUSINESS_TIMEZONE = "America/Sao_Paulo"
WORK_START_TIME = time(7, 0)
WORK_END_TIME = time(18, 0)
BOT_SEND_MESSAGE_URL = os.getenv("BOT_SEND_MESSAGE_URL", "http://127.0.0.1:3000/send-message").strip()
OFFHOURS_FOLLOWUP_TEMPLATE = (
    "Oi! Agora estamos online. Vi sua mensagem e posso te ajudar com isso agora. "
    "Se preferir, já te passo o melhor canal para seguir."
)

# Thread para salvamento periódico
_last_save_time = time_module.time()
_save_interval = 30  # Salva a cada 30 segundos
_persistence_thread_running = True
_offhours_worker_running = True


def _business_now() -> datetime:
    return datetime.now(ZoneInfo(BUSINESS_TIMEZONE))


def _is_within_business_hours(now_dt: Optional[datetime] = None) -> bool:
    now_dt = now_dt or _business_now()
    current = now_dt.time()
    return WORK_START_TIME <= current < WORK_END_TIME


def _next_business_start(now_dt: Optional[datetime] = None) -> datetime:
    now_dt = now_dt or _business_now()
    start_today = now_dt.replace(
        hour=WORK_START_TIME.hour,
        minute=WORK_START_TIME.minute,
        second=0,
        microsecond=0,
    )
    end_today = now_dt.replace(
        hour=WORK_END_TIME.hour,
        minute=WORK_END_TIME.minute,
        second=0,
        microsecond=0,
    )
    if now_dt < start_today:
        return start_today
    if now_dt >= end_today:
        return start_today + timedelta(days=1)
    return now_dt


def _register_offhours_followup(contact_id: str, original_message: str) -> None:
    now_dt = _business_now()
    followup_at = _next_business_start(now_dt)
    with global_lock:
        offhours_followups_by_contact[contact_id] = {
            "status": "pending",
            "original_message": str(original_message or "").strip(),
            "received_at": now_dt.isoformat(),
            "followup_after": followup_at.isoformat(),
            "attempts": 0,
            "last_error": "",
        }


def _send_offhours_followup(contact_id: str) -> bool:
    payload = {
        "phone": contact_id,
        "message": OFFHOURS_FOLLOWUP_TEMPLATE,
        "manual_lock": False,
    }
    response = requests.post(BOT_SEND_MESSAGE_URL, json=payload, timeout=20)
    if response.status_code >= 400:
        raise RuntimeError(f"bot_http_{response.status_code}: {response.text[:300]}")
    add_message = {"role": "assistant", "content": OFFHOURS_FOLLOWUP_TEMPLATE}
    with global_lock:
        if contact_id not in conversation_history:
            conversation_history[contact_id] = [{"role": "system", "content": _load_system_prompt()}]
        conversation_history[contact_id].append(add_message)
    return True


def _offhours_followup_worker() -> None:
    while _offhours_worker_running:
        try:
            time_module.sleep(10)
            if not _is_within_business_hours():
                continue

            now_dt = _business_now()
            to_process: List[str] = []
            with global_lock:
                for cid, state in offhours_followups_by_contact.items():
                    if str(state.get("status", "")).lower() != "pending":
                        continue
                    due_str = str(state.get("followup_after") or "").strip()
                    if not due_str:
                        to_process.append(cid)
                        continue
                    try:
                        due_dt = dateparser.parse(due_str)
                        if due_dt and due_dt <= now_dt:
                            to_process.append(cid)
                    except Exception:
                        to_process.append(cid)

            for cid in to_process:
                try:
                    _send_offhours_followup(cid)
                    with global_lock:
                        state = offhours_followups_by_contact.get(cid, {})
                        state["status"] = "sent"
                        state["sent_at"] = _business_now().isoformat()
                        state["last_error"] = ""
                        offhours_followups_by_contact[cid] = state
                    safe_print(f"[OFFHOURS] Follow-up enviado para {cid}")
                except Exception as send_error:
                    with global_lock:
                        state = offhours_followups_by_contact.get(cid, {})
                        attempts = int(state.get("attempts") or 0) + 1
                        state["attempts"] = attempts
                        state["last_error"] = str(send_error)
                        state["followup_after"] = (_business_now() + timedelta(minutes=5)).isoformat()
                        offhours_followups_by_contact[cid] = state
                    safe_print(f"[OFFHOURS] Erro ao enviar follow-up para {cid}: {send_error}")
        except Exception as worker_error:
            safe_print(f"[OFFHOURS] Worker error: {worker_error}")

def _periodic_save():
    """Thread que salva o estado periodicamente usando o lock global"""
    global _last_save_time
    while _persistence_thread_running:
        try:
            time_module.sleep(5)  # Verifica a cada 5 segundos
            current_time = time_module.time()
            if current_time - _last_save_time >= _save_interval:
                with global_lock:
                    conversation_persistence.save_conversation_state(
                        conversation_history,
                        lead_data_by_contact,
                        scheduling_sessions,
                        seller_by_contact,
                        salesforce_leads_by_contact,
                        pipedrive_deals_by_contact,
                        calendar_events_by_contact,
                        offhours_followups_by_contact,
                    )
                _last_save_time = current_time
        except Exception as e:
            # print seguro para evitar erros de unicode
            safe_print(f"[PERSISTENCE] [ERRO] Erro no salvamento periódico: {e}")

# Inicia thread de salvamento periódico
_persistence_thread = threading.Thread(target=_periodic_save, daemon=True)
_persistence_thread.start()
print(f"[INIT] Thread de salvamento periódico iniciada (intervalo: {_save_interval}s)")
_offhours_followup_thread = threading.Thread(target=_offhours_followup_worker, daemon=True)
_offhours_followup_thread.start()
print("[INIT] Thread de follow-up fora do horário iniciada")

def _select_two_day_slots(slots: List[Dict[str, datetime]]) -> List[Dict[str, datetime]]:
    if not slots:
        return []
    unique: List[Dict[str, datetime]] = []
    seen = set()
    for s in slots:
        try:
            key = (s["start"].isoformat(), s["end"].isoformat())
        except Exception:
            continue
        if key in seen:
            continue
        seen.add(key)
        unique.append(s)
    unique.sort(key=lambda x: x["start"])

    def _is_morning(dt: datetime) -> bool:
        return dt.time() < time(12, 0)

    def _is_afternoon(dt: datetime) -> bool:
        return dt.time() >= time(13, 0)

    by_day: Dict[Any, List[Dict[str, datetime]]] = {}
    for s in unique:
        d = s["start"].date()
        by_day.setdefault(d, []).append(s)

    days = sorted(by_day.keys())
    if len(days) < 2:
        return unique[:3]

    day_double = None
    for d in days:
        items = by_day.get(d) or []
        has_m = any(_is_morning(it["start"]) for it in items)
        has_a = any(_is_afternoon(it["start"]) for it in items)
        if has_m and has_a:
            day_double = d
            break
    if day_double is None:
        return unique[:3]

    day_single = None
    for d in days:
        if d == day_double:
            continue
        day_single = d
        break
    if day_single is None:
        return unique[:3]

    single_slot = (by_day.get(day_single) or [None])[0]
    if not single_slot:
        return unique[:3]

    double_items = by_day.get(day_double) or []
    morning_slot = None
    afternoon_slot = None
    for s in double_items:
        if morning_slot is None and _is_morning(s["start"]):
            morning_slot = s
        if afternoon_slot is None and _is_afternoon(s["start"]):
            afternoon_slot = s
        if morning_slot and afternoon_slot:
            break
    if not (morning_slot and afternoon_slot):
        return unique[:3]

    selected = [single_slot, morning_slot, afternoon_slot]
    final = []
    seen2 = set()
    for s in selected:
        key = (s["start"].isoformat(), s["end"].isoformat())
        if key in seen2:
            continue
        seen2.add(key)
        final.append(s)
    return final[:3] if len(final) >= 3 else unique[:3]

# Carrega configuração de agendas
CONFIG_PATH = os.path.join(os.path.dirname(__file__), "scheduling.config.json")
SCHED_CFG: Dict[str, Any] = {}
if os.path.exists(CONFIG_PATH):
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        SCHED_CFG = json.load(f)
DEFAULT_CFG = SCHED_CFG.get("default", {
    "calendarId": "seller-default@example.com",
    "timezone": "America/Sao_Paulo",
    "meetingDurationMinutes": 30,
    "workStart": "08:00",
    "workEnd": "17:30",
})

# Carrega configuração de roteamento e perguntas por setor
ROUTING_CFG_PATH = os.path.join(os.path.dirname(__file__), "routing.config.json")
ROUTE_CFG: Dict[str, Any] = {}
if os.path.exists(ROUTING_CFG_PATH):
    with open(ROUTING_CFG_PATH, "r", encoding="utf-8") as f:
        ROUTE_CFG = json.load(f)

SAFE_PUBLIC_EMAILS = {
    "support@example.com",
    "procurement@example.com",
}
INHIRE_JOBS_URL = "https://silicon.inhire.app/vagas"

def _valid_routing_seller_identity():
    valid_names = set()
    valid_emails = set()
    routing = ROUTE_CFG.get("routing", {}) or {}
    sellers = []
    default_seller = routing.get("defaultSeller")
    if isinstance(default_seller, dict):
        sellers.append(default_seller)
    for rule in routing.get("rules", []) or []:
        seller = (rule or {}).get("seller")
        if isinstance(seller, dict):
            sellers.append(seller)
    for seller in sellers:
        name = str(seller.get("name") or "").strip().lower()
        email = str(seller.get("email") or "").strip().lower()
        if name:
            valid_names.add(name)
        if email:
            valid_emails.add(email)
    return valid_names, valid_emails

def _seller_is_valid_for_current_routing(seller: Dict[str, Any], valid_names: set, valid_emails: set) -> bool:
    if not isinstance(seller, dict) or not seller:
        return False
    name = str(seller.get("name") or "").strip().lower()
    email = str(seller.get("email") or "").strip().lower()
    if "system placeholder" in name or email == "alerts@example.com":
        return False
    if email and email in valid_emails:
        return True
    if name and name in valid_names:
        return True
    if name == "vendedor default":
        return True
    return False

def _prune_stale_routing_state() -> None:
    valid_names, valid_emails = _valid_routing_seller_identity()
    removed_sellers = 0
    removed_sessions = 0
    for cid in list(seller_by_contact.keys()):
        seller = seller_by_contact.get(cid)
        if _seller_is_valid_for_current_routing(seller, valid_names, valid_emails):
            continue
        seller_by_contact.pop(cid, None)
        removed_sellers += 1
        history = conversation_history.get(cid)
        if isinstance(history, list) and history:
            conversation_history[cid] = [
                m for m in history
                if not (
                    isinstance(m, dict)
                    and m.get("role") == "system"
                    and str(m.get("content") or "").startswith("VENDEDOR ROTEADO:")
                )
            ]
    for cid in list(scheduling_sessions.keys()):
        session = scheduling_sessions.get(cid) or {}
        impersonate = str(session.get("impersonateEmail") or session.get("impersonate_email") or "").strip().lower()
        if impersonate and impersonate not in valid_emails:
            scheduling_sessions.pop(cid, None)
            removed_sessions += 1
    if removed_sellers or removed_sessions:
        print(f"[ROUTING] [CLEANUP] seller_by_contact: removidos {removed_sellers}; scheduling_sessions: removidas {removed_sessions}.")

_prune_stale_routing_state()

def _extract_ddd(from_id: Optional[str]) -> Optional[str]:
    # Extrai DDD do telefone brasileiro, assumindo formato '55<DDD><número>'
    if not from_id:
        print(f"[ROUTING] [DDD] from_id é None, retornando None")
        return None
    print(f"[ROUTING] [DDD] Extraindo DDD de: {from_id}")
    m = re.search(r"55(\d{2})\d+", from_id)
    if m:
        ddd = m.group(1)
        print(f"[ROUTING] [DDD] DDD extraído: {ddd}")
        return ddd
    else:
        print(f"[ROUTING] [DDD] Nenhum DDD encontrado no padrão 55XX...")
        return None

def _infer_state_from_ddd(ddd: str) -> Optional[str]:
    """
    Infere o estado brasileiro a partir do DDD.
    Retorna a sigla do estado em minúsculas (ex: 'pr', 'sp', 'sc').
    """
    ddd_to_state = {
        # Paraná
        "41": "pr", "42": "pr", "43": "pr", "44": "pr", "45": "pr", "46": "pr",
        # São Paulo
        "11": "sp", "12": "sp", "13": "sp", "14": "sp", "15": "sp", "16": "sp",
        "17": "sp", "18": "sp", "19": "sp",
        # Santa Catarina
        "47": "sc", "48": "sc", "49": "sc",
        # Rio Grande do Sul
        "51": "rs", "53": "rs", "54": "rs", "55": "rs",
        # Rio de Janeiro
        "21": "rj", "22": "rj", "24": "rj",
        # Minas Gerais
        "31": "mg", "32": "mg", "33": "mg", "34": "mg", "35": "mg", "37": "mg", "38": "mg",
        # Espírito Santo
        "27": "es", "28": "es",
        # Bahia
        "71": "ba", "73": "ba", "74": "ba", "75": "ba", "77": "ba",
        # Pernambuco
        "81": "pe", "87": "pe",
        # Ceará
        "85": "ce", "88": "ce",
        # Goiás
        "61": "go", "62": "go", "64": "go",
        # Distrito Federal
        "61": "df",
        # Mato Grosso
        "65": "mt", "66": "mt",
        # Mato Grosso do Sul
        "67": "ms",
        # Acre
        "68": "ac",
        # Rondônia
        "69": "ro",
        # Amazonas
        "92": "am", "97": "am",
        # Pará
        "91": "pa", "93": "pa", "94": "pa",
        # Roraima
        "95": "rr",
        # Amapá
        "96": "ap",
        # Tocantins
        "63": "to",
        # Alagoas
        "82": "al",
        # Sergipe
        "79": "se",
        # Paraíba
        "83": "pb",
        # Rio Grande do Norte
        "84": "rn",
        # Piauí
        "86": "pi", "89": "pi",
        # Maranhão
        "98": "ma", "99": "ma",
    }
    state = ddd_to_state.get(ddd)
    if state:
        print(f"[ROUTING] [ESTADO] Estado inferido do DDD {ddd}: {state.upper()}")
    else:
        print(f"[ROUTING] [ESTADO] DDD {ddd} não encontrado no mapeamento")
    return state

def _parse_city_state(text: Optional[str]) -> Dict[str, Optional[str]]:
    """Extrai cidade e UF de entradas como 'Curitiba', 'Curitiba-PR', 'Curitiba/PR' ou 'Curitiba, PR'."""
    city = None
    state = None
    t = (text or "").strip()
    if not t:
        return {"city": None, "state": None}
    m = re.match(r"\s*([A-Za-zÀ-ÿ'´`\- ]+)\s*[-/,]\s*([A-Za-z]{2})\s*$", t)
    if m:
        city = m.group(1).strip()
        state = m.group(2).lower()
    else:
        city = t
    return {"city": city, "state": state}

def _extract_fields(text: str) -> Dict[str, Any]:
    t = (text or "").strip()
    low = t.lower()
    out: Dict[str, Any] = {}
    m_name = re.search(r"(?i)meu\s+nome\s+e\s+([a-zà-ÿ][a-zà-ÿ\s\-']{1,50})", t) or re.search(r"(?i)meu\s+nome\s+é\s+([a-zà-ÿ][a-zà-ÿ\s\-']{1,50})", t) or re.search(r"(?i)me\s+chamo\s+([a-zà-ÿ][a-zà-ÿ\s\-']{1,50})", t)
    if m_name:
        name = m_name.group(1).strip()
        name = re.split(r"[\.,;\n]", name)[0].strip()
        if name:
            out["Contato"] = name
    cs = _parse_city_state(t)
    if cs.get("city"):
        out["city"] = cs.get("city")
    if cs.get("state"):
        out["state"] = cs.get("state")
    if any(k in low for k in ["privado", "empresa privada"]):
        out["tipo_cliente"] = "privado"
    elif any(k in low for k in ["público", "publico", "prefeitura", "órgão", "orgao"]):
        out["tipo_cliente"] = "público"
    places = [
        "galpão", "galpao", "pátio", "patio", "estacionamento",
        "fábrica", "fabrica", "escritório", "escritorio", "sede",
        "linha de produção", "linha de producao", "depósito", "deposito",
        "armazém", "armazem"
    ]
    for w in places:
        if w in low:
            out["tipo_lugar"] = w
            break
    segments = ["industrial", "comércio", "comercio", "logística", "logistica", "saúde", "saude", "educação", "educacao", "agrícola", "agricola"]
    for s in segments:
        if s in low:
            out["segmento"] = s
            break
    if any(k in low for k in ["projeto luminotécnico", "projeto luminotecnico", "projeto"]):
        val = "sim"
        if any(n in low for n in ["não", "nao", "ainda não", "ainda nao", "sem"]):
            val = "não"
        out["projeto_luminotecnico"] = val
    m = re.search(r"(\d{2,5})\s*(m2|m²|m\^2|metros|m)", low)
    if m:
        out["tamanho"] = m.group(0)
    if any(k in low for k in ["orçamento", "orcamento", "trocar a iluminação", "trocar a iluminacao", "troca de iluminacao", "iluminação", "iluminacao"]):
        out["need"] = t
    return {k: v for k, v in out.items() if v}

def _detect_sector(text: str) -> Optional[str]:
    s_defs = (ROUTE_CFG.get("sectors") or {})
    low = text.lower()
    for sector, meta in s_defs.items():
        for kw in meta.get("keywords", []):
            k = (kw or "").lower()
            if k == "ip":
                if re.search(r"\bip\b", low):
                    return sector
            elif k and k in low:
                return sector
    return None

def _questions_for_sector(sector: str):
    """Retorna as perguntas do setor do assistant.config.json (mais completo)"""
    # Tenta carregar assistant.config.json primeiro (mais completo)
    assistant_cfg_path = os.path.join(os.path.dirname(__file__), "assistant.config.json")
    if os.path.exists(assistant_cfg_path):
        try:
            with open(assistant_cfg_path, "r", encoding="utf-8") as f:
                assistant_cfg = json.load(f)
                extraction_fields = ((assistant_cfg.get("sectors") or {}).get(sector) or {}).get("extraction_fields", [])
                if extraction_fields:
                    # Retorna as perguntas do assistant.config.json
                    return extraction_fields
        except Exception as e:
            print(f"[AVISO] Erro ao carregar assistant.config.json: {e}")
    
    # Fallback para routing.config.json (formato antigo)
    return ((ROUTE_CFG.get("sectors") or {}).get(sector) or {}).get("questions", [])

def _crm_minimum_questions():
    return [
        "Qual é seu nome completo?",
        "Qual é seu e-mail?",
        "Qual é seu telefone?",
        "Qual é o nome da empresa?",
    ]

def _prepare_salesforce_data(data: Dict[str, Any], sector: Optional[str] = None) -> Dict[str, Any]:
    """
    Prepara todos os dados coletados para o Salesforce, mapeando por setor.
    """
    lead_data = {
        "contact_name": data.get("Contato") or data.get("nome") or None,
        "nome": data.get("Contato") or data.get("nome") or None,
        "email": data.get("email"),
        "phone": data.get("phone") or data.get("telefone"),
        "mobile": data.get("celular") or data.get("whatsapp"),
        "sector": sector,
        "company": data.get("empresa") or data.get("Company") or None,
        "empresa": data.get("empresa") or data.get("Company") or None,
        "segment": data.get("segmento"),
        "segmento": data.get("segmento"),
        "source": data.get("source") or "WhatsApp",
        "city": data.get("city") or data.get("cidade"),
        "cidade": data.get("city") or data.get("cidade"),
        "state": data.get("state") or data.get("estado") or data.get("uf"),
        "estado": data.get("state") or data.get("estado") or data.get("uf"),
        "uf": data.get("state") or data.get("estado") or data.get("uf"),
        "cep": data.get("cep") or data.get("postal_code"),
        "endereco": data.get("endereco") or data.get("rua") or data.get("street") or data.get("localizacao"),
        "rua": data.get("endereco") or data.get("rua") or data.get("street"),
        "cargo": data.get("cargo") or data.get("title"),
        "title": data.get("cargo") or data.get("title"),
        "website": data.get("website") or data.get("site"),
    }
    
    # Adiciona dados específicos por setor
    if sector == "industrial":
        lead_data.update({
            "tipo_lugar": data.get("tipo_lugar") or data.get("tipo_local") or data.get("tipo_de_lugar"),
            "tipo_local": data.get("tipo_lugar") or data.get("tipo_local") or data.get("tipo_de_lugar"),
            "tamanho": data.get("tamanho") or data.get("area") or data.get("dimensoes") or data.get("m2") or data.get("m²"),
            "area": data.get("area") or data.get("tamanho") or data.get("dimensoes") or data.get("m2") or data.get("m²"),
            "dimensoes": data.get("dimensoes") or data.get("tamanho") or data.get("area"),
            "m2": data.get("m2") or data.get("m²") or data.get("area"),
            "m²": data.get("m²") or data.get("m2") or data.get("area"),
            "projeto_luminotecnico": data.get("projeto_luminotecnico") or data.get("projeto") or data.get("ja_tem_projeto"),
            "publico_privado": data.get("publico_privado") or data.get("publico") or data.get("privado"),
            "nivel_iluminacao": data.get("nivel_iluminacao") or data.get("iluminancia") or data.get("lux"),
            "iluminancia": data.get("iluminancia") or data.get("nivel_iluminacao") or data.get("lux"),
        })
    elif sector == "esportivo":
        lead_data.update({
            "tipo_local": data.get("tipo_local") or data.get("tipo_lugar") or data.get("estadio") or data.get("quadra") or data.get("ginasio") or data.get("arena"),
            "dimensoes": data.get("dimensoes") or data.get("tamanho") or data.get("area") or data.get("100m x 70m"),
            "iluminancia": data.get("iluminancia") or data.get("nivel_iluminacao") or data.get("lux"),
            "projeto_luminotecnico": data.get("projeto_luminotecnico") or data.get("projeto") or data.get("ja_tem_projeto"),
            "segmento": data.get("segmento") or data.get("clube") or data.get("prefeitura") or data.get("privado"),
        })
    elif sector == "cidades":
        lead_data.update({
            "produto": data.get("produto") or data.get("solar") or data.get("led") or data.get("bateria") or data.get("iluminacao"),
            "localizacao": data.get("localizacao") or data.get("endereco_projeto") or data.get("endereco"),
            "projeto_orcamento": data.get("projeto_orcamento") or data.get("projeto") or data.get("orcamento"),
            "licitacao": data.get("licitacao"),
        })
    elif sector == "grow":
        lead_data.update({
            "estrutura": data.get("estrutura") or data.get("estufa") or data.get("casa_vegetacao"),
            "cultivo": data.get("cultivo") or data.get("tipo_cultivo"),
            "muda": data.get("muda") or data.get("mudas"),
            "area": data.get("area") or data.get("dimensoes") or data.get("m2") or data.get("m²"),
        })
    elif sector == "usinas":
        lead_data.update({
            "tipo_area": data.get("tipo_area") or data.get("area_disponivel") or data.get("area"),
            "capital_proprio_ou_externo": data.get("capital_proprio_ou_externo") or data.get("capital"),
            "objetivo_projeto": data.get("objetivo_projeto") or data.get("intencao_projeto"),
            "localidade": data.get("localidade") or data.get("cidade") or data.get("city"),
            "cidade": data.get("cidade") or data.get("city") or data.get("localidade"),
            "city": data.get("city") or data.get("cidade") or data.get("localidade"),
        })
    
    # Remove None values
    return {k: v for k, v in lead_data.items() if v is not None}


def _route_seller(ddd: Optional[str], state: Optional[str], sector: Optional[str]) -> Dict[str, Any]:
    print(f"[ROUTING] [FUNCAO] _route_seller chamada com: DDD={ddd}, Estado={state}, Setor={sector}")
    routing = ROUTE_CFG.get("routing", {})
    rules = routing.get("rules", [])
    ddd_low = (ddd or "").lower()
    state_low = (state or "").lower()
    sector_low = (sector or "").lower()
    
    print(f"[ROUTING] [FUNCAO] Total de regras: {len(rules)}")
    print(f"[ROUTING] [FUNCAO] Valores normalizados: DDD={ddd_low}, Estado={state_low}, Setor={sector_low}")

    random_industrial_ddds = {"41", "11", "13"}
    random_industrial_names = ["gisele", "jean", "pedro", "thiago"]

    # Setores não-industriais: regras específicas (sem DDD/estado) têm prioridade
    if sector_low and sector_low != "industrial":
        print(f"[ROUTING] [FUNCAO] Setor não-industrial detectado, procurando regras sem DDD/estado...")
        for i, r in enumerate(rules):
            sectors = [sec.lower() for sec in r.get("sectors", [])]
            ddds = [d.lower() for d in r.get("ddds", [])]
            states = [s.lower() for s in r.get("states", [])]
            print(f"[ROUTING] [FUNCAO] Regra {i+1}: setores={sectors}, ddds={ddds}, states={states}")
            if (sector_low in sectors) and (not ddds and not states):
                seller = r.get("seller", {})
                print(f"[ROUTING] [FUNCAO] [MATCH] Regra {i+1} corresponde! Vendedor: {seller.get('name', 'N/A')}")
                return seller

    # Regra especial industrial: DDD 41/11/13 sorteia sempre entre os 4 consultores industriais
    if sector_low == "industrial" and ddd_low in random_industrial_ddds:
        random_pool: List[Dict[str, Any]] = []
        seen_keys = set()
        for r in rules:
            sectors = [sec.lower() for sec in r.get("sectors", [])]
            if sectors and "industrial" not in sectors:
                continue
            seller = r.get("seller", {}) or {}
            seller_name = str(seller.get("name", "")).lower()
            if not any(token in seller_name for token in random_industrial_names):
                continue
            seller_key = (seller.get("email"), seller.get("name"))
            if seller_key in seen_keys:
                continue
            seen_keys.add(seller_key)
            random_pool.append(seller)
        if random_pool:
            picked = random.choice(random_pool)
            print(f"[ROUTING] [FUNCAO] [RANDOM] DDD {ddd_low} sorteado para: {picked.get('name', 'N/A')}")
            return picked

    # Passo 1: correspondência exata por DDD para industrial
    if sector_low == "industrial" and ddd_low:
        print(f"[ROUTING] [FUNCAO] Setor industrial com DDD, procurando correspondência exata por DDD...")
        for i, r in enumerate(rules):
            sectors = [sec.lower() for sec in r.get("sectors", [])]
            ddds = [d.lower() for d in r.get("ddds", [])]
            print(f"[ROUTING] [FUNCAO] Regra {i+1}: setores={sectors}, ddds={ddds}")
            if ddd_low in ddds and (sector_low in sectors or not sectors):
                seller = r.get("seller", {})
                print(f"[ROUTING] [FUNCAO] [MATCH] Regra {i+1} corresponde por DDD! Vendedor: {seller.get('name', 'N/A')}")
                return seller

    # Passo 2: fallback por estado para industrial quando não houve match por DDD
    if sector_low == "industrial" and state_low:
        print(f"[ROUTING] [FUNCAO] Setor industrial com estado, procurando correspondência por estado...")
        for i, r in enumerate(rules):
            sectors = [sec.lower() for sec in r.get("sectors", [])]
            ddds = [d.lower() for d in r.get("ddds", [])]
            states = [s.lower() for s in r.get("states", [])]
            print(f"[ROUTING] [FUNCAO] Regra {i+1}: setores={sectors}, ddds={ddds}, states={states}")
            if state_low in states and (sector_low in sectors or not sectors):
                seller = r.get("seller", {})
                print(f"[ROUTING] [FUNCAO] [MATCH] Regra {i+1} corresponde por estado! Vendedor: {seller.get('name', 'N/A')}")
                return seller

    default_seller = routing.get("defaultSeller", {})
    print(f"[ROUTING] [FUNCAO] [FALLBACK] Nenhuma regra correspondeu, usando vendedor padrão: {default_seller.get('name', 'N/A')}")
    return default_seller

def _summarize_data(data: Dict[str, Any]) -> str:
    parts = []
    for k, v in data.items():
        if v:
            parts.append(f"{k}: {v}")
    return "\n".join(parts)

def _recent_conversation_excerpt(contact_id: str, limit: int = 6) -> str:
    msgs = conversation_history.get(contact_id) or []
    lines: List[str] = []
    for msg in reversed(msgs):
        role = str(msg.get("role", "")).strip().lower()
        if role not in ("user", "assistant"):
            continue
        content = str(msg.get("content", "")).strip()
        if not content:
            continue
        content = re.sub(r"\[DATA ATUAL:[^\]]+\]\s*", "", content, flags=re.IGNORECASE).strip()
        if not content:
            continue
        prefix = "Cliente" if role == "user" else "Iris"
        lines.append(f"{prefix}: {content}")
        if len(lines) >= limit:
            break
    return "\n".join(reversed(lines))

def _build_slack_message(
    summary: str,
    scheduling_success: bool = False,
    created_event: Optional[Dict] = None,
    start_dt_scheduled: Optional[datetime] = None,
    reuniao_urgente: bool = False,
    cliente_nao_quer_reuniao: bool = False,
    sf_link: str = "",
    pipedrive_link: str = ""
) -> str:
    """
    Monta uma mensagem única e completa para o Slack com todas as informações.
    
    Args:
        summary: Resumo da conversa/lead
        scheduling_success: Se a reunião foi agendada com sucesso
        created_event: Dados do evento criado no Google Calendar
        start_dt_scheduled: Data/hora da reunião agendada
        reuniao_urgente: Se é uma reunião urgente
        cliente_nao_quer_reuniao: Se o cliente não quis reunião
        sf_link: Link do lead no Salesforce
    
    Returns:
        Mensagem formatada para o Slack
    """
    msg_parts = []
    
    # Cabeçalho
    if reuniao_urgente:
        msg_parts.append("[URGENTE] *REUNIÃO URGENTE - RESPOSTA RÁPIDA NECESSÁRIA* [URGENTE]")
    elif scheduling_success and created_event and start_dt_scheduled:
        when_txt = start_dt_scheduled.strftime('%d/%m/%Y às %H:%M')
        msg_parts.append(f"[OK] *Reunião Agendada: {when_txt}*")
    elif cliente_nao_quer_reuniao:
        msg_parts.append("[LEAD] *Novo Lead - Sem Agendamento*")
    else:
        msg_parts.append("[LEAD] *Novo Lead via WhatsApp*")
    
    msg_parts.append("")  # Linha em branco
    
    # Resumo da conversa
    msg_parts.append("*Resumo da Conversa:*")
    msg_parts.append(summary)
    msg_parts.append("")  # Linha em branco
    
    # Status do agendamento
    if reuniao_urgente:
        msg_parts.append("[AVISO] Cliente precisa de resposta rápida. Por favor, entre em contato por telefone ou WhatsApp *O QUANTO ANTES*.")
    elif scheduling_success and created_event and start_dt_scheduled:
        msg_parts.append("[OK] Reunião confirmada e agendada no calendário.")
    elif cliente_nao_quer_reuniao:
        msg_parts.append("[INFO] Cliente não quis agendar reunião, mas precisa de orçamento. Por favor, entre em contato por telefone ou WhatsApp.")
    else:
        msg_parts.append("[INFO] Por favor, entre em contato por telefone ou WhatsApp.")
    
    msg_parts.append("")  # Linha em branco
    
    # Links
    links_section = []
    
    # Link da reunião (se houver)
    if scheduling_success and created_event:
        calendar_link = created_event.get('htmlLink', '')
        if calendar_link:
            links_section.append(f"[AGENDAMENTO] *Link da Reunião:* {calendar_link}")
    
    # Link do Salesforce (se houver e não for cidades)
    # Para cidades, NÃO mostra link do Salesforce, apenas Pipedrive
    if sf_link and not pipedrive_link:
        links_section.append(f"[SALESFORCE] *Link do Salesforce:* {sf_link}")
    
    # Link do Pipedrive (se houver - para cidades)
    # Para cidades, mostra APENAS o link do Pipedrive
    if pipedrive_link:
        links_section.append(f"[PIPEDRIVE] *Link do Pipedrive:* {pipedrive_link}")
    
    if links_section:
        msg_parts.append("---")
        msg_parts.extend(links_section)
    
    return "\n".join(msg_parts)

def _build_sf_lead_link(lead_id: Optional[str]) -> str:
    if not lead_id:
        return ""
    host = os.getenv("SALESFORCE_INSTANCE_HOST") or os.getenv("SALESFORCE_INSTANCE_URL") or "login.salesforce.com"
    host = host.replace("https://", "").replace("http://", "").strip("/")
    return f"https://{host}/lightning/r/Lead/{lead_id}/view"

def _start_lead(contact_id: str, text: str, from_id: Optional[str]) -> str:
    sector = _detect_sector(text)
    seed = _extract_fields(text)
    lead_sessions[contact_id] = {
        "stage": "collect",
        "sector": sector,
        "data": {
            "source": "WhatsApp",
            "from": from_id,
            **seed,
        },
        "pending_questions": [],
    }
    lead_data_by_contact[contact_id] = {"sector": sector, "data": lead_sessions[contact_id]["data"]}
    sess = lead_sessions[contact_id]
    data = sess["data"]
    q = None
    if not data.get("Contato"):
        q = "Qual é seu nome?"
    elif not (data.get("city") or data.get("localizacao")):
        q = "Qual a cidade?"
    elif sector:
        for pq in _questions_for_sector(sector):
            if not data.get(pq):
                q = pq
                break
    else:
        q = "Qual o tipo de lugar?"
    if q:
        sess["pending_questions"] = [q]
        sess["last_question"] = q
    intro = "Oi! Sou a Íris, tudo bem? "
    ack = ""
    if _is_lead_intent(text):
        ack = "Vi seu pedido de orçamento. "
    return f"{intro}{ack}{q}" if q else f"{intro}{ack}"

def _continue_lead(contact_id: str, text: str) -> str:
    sess = lead_sessions.get(contact_id)
    if not sess:
        return _start_lead(contact_id, text, None)
    data = sess.get("data", {})
    last_q = sess.get("last_question")

    def _is_confusion(t: str) -> bool:
        low = (t or "").lower().strip()
        return (
            "como assim" in low
            or "não entendi" in low
            or "nao entendi" in low
            or "pode explicar" in low
            or "explica melhor" in low
            or "o que é" in low
            or "oq é" in low
            or "o que significa" in low
        )

    def _clarify_for_question(q: str) -> str:
        qlow = (q or "").lower()
        if "dimensões" in qlow and "iluminância" in qlow:
            return (
                "Claro! Por dimensões, me refiro ao tamanho do local (ex.: comprimento e largura do campo, altura das luminárias). "
                "E por exigências de iluminância, é o nível de luz em lux exigido (ex.: treino, jogo oficial, transmissão TV). "
                "Se não tiver os números agora, posso estimar e ajustar depois. Pode me dizer as dimensões aproximadas ou o nível desejado?"
            )
        if "projeto luminotécnico" in qlow:
            return (
                "Sem problema! Projeto luminotécnico é um estudo técnico que calcula quantas luminárias usar, potência e níveis de luz. "
                "Se ainda for prévio, podemos avançar com estimativa e detalhar depois. Você tem algum documento ou só uma ideia inicial?"
            )
        return "Claro! Posso explicar melhor. Me traga um pouco mais de detalhe sobre isso para eu registrar direitinho."

    def _sector_from_text(t: str) -> Optional[str]:
        s = _detect_sector(t)
        if s:
            return s
        low = (t or "").lower()
        usinas_investment_terms = [
            "usina de investimento",
            "usinas de investimento",
            "investimento em usina",
            "investimento em usinas",
            "investir em usina",
            "investir em usinas",
            "rentabilidade em usinas",
            "rentabilidade de usinas",
            "rentabilidade de usina",
            "rentabilidade em usina",
            "mercado livre",
            "recebíveis mensais",
            "recebiveis mensais",
            "venda da energia",
            "vender energia",
            "investidor solar",
        ]
        industrial_solar_terms = [
            "orçamento de usina",
            "orcamento de usina",
            "orçamento para usina",
            "orcamento para usina",
            "usina fotovoltaica",
            "solar fotovoltaica",
            "projeto solar",
            "usina solar",
            "geração própria",
            "geracao propria",
            "abater consumo",
            "consumo próprio",
            "consumo proprio",
            "geero",
        ]
        # Prioridade: verificar palavras-chave específicas primeiro
        if any(k in low for k in ["estádio", "estadio", "arena", "quadra", "ginásio", "ginasio", "alta eficiência", "alta eficiencia"]):
            return "esportivo"
        if any(k in low for k in ["estufa", "casa de vegetação", "casa de vegetacao", "cultivo", "grow", "hortaliças", "hortalicas", "eucalipto", "pinus", "café", "cafe", "muda", "mudas", "microverde"]):
            return "grow"
        if any(k in low for k in usinas_investment_terms):
            return "usinas"
        if any(k in low for k in industrial_solar_terms):
            return "industrial"
        # Cidades: precisa ter palavras-chave de licitação/prefeitura/órgão público
        # Inclui siglas de órgãos públicos (CRC, CRCs, CRP, CREA, CRM, OAB, etc)
        # Verifica também se a empresa mencionada parece ser órgão público
        org_publico_keywords = ["prefeitura", "município", "municipio", "licitação", "licitacao", "iluminação pública", "iluminacao publica", "via pública", "via publica", "rua", " ip ", "crc", "crcpr", "crp", "crea", "crm", "oab", "conselho regional", "conselho", "órgão público", "orgao publico", "autarquia", "fundação pública", "fundacao publica", "empresa pública", "empresa publica", "governo", "secretaria", "estado", "federal"]
        if any(k in low for k in org_publico_keywords):
            return "cidades"
        # Industrial: solar, empresa privada, etc (tem prioridade sobre cidades se não houver palavras-chave de licitação)
        # IMPORTANTE: "solar", "fotovoltaica", "usina solar" são industrial, NÃO iluminação
        if any(k in low for k in ["usina solar", "fotovoltaica", "energia solar", "solar fotovoltaica", "bess"]):
            return "industrial"
        if any(k in low for k in ["empresa", "indústria", "industria", "fábrica", "fabrica", "galpão", "galpao", "pátio", "patio", "estacionamento", "estacionamentos", "iluminação", "iluminacao"]):
            return "industrial"
        return None

    def _map_answer(q: str, ans: str) -> None:
        data[q] = ans
        low = q.lower()
        if "nome" in low:
            data["Contato"] = ans
        elif "e-mail" in low or "email" in low:
            data["email"] = ans
        elif "telefone" in low:
            data["phone"] = ans
        elif "empresa" in low:
            data["empresa"] = ans
        elif "cidade" in low or "localização" in low or "localizacao" in low or "município" in low or "municipio" in low:
            cs = _parse_city_state(ans)
            data["city"] = cs.get("city")
            data["state"] = cs.get("state")
        elif "segmento" in low:
            data["segmento"] = ans
        elif "público" in low or "publico" in low:
            data["tipo_cliente"] = ans
        elif "tipo de lugar" in low or "tipo de local" in low or "instalação" in low or "instalacao" in low:
            data["tipo_lugar"] = ans
        elif "projeto luminotécnico" in low or "projeto luminotecnico" in low:
            a_low = (ans or "").lower()
            val = "sim"
            if any(n in a_low for n in ["não", "nao", "sem", "ainda não", "ainda nao"]):
                val = "não"
            data["projeto_luminotecnico"] = val
        elif "tamanho" in low or "dimensões" in low or "dimensoes" in low:
            a_low = (ans or "").lower()
            val = ans
            if any(n in a_low for n in ["não sei", "nao sei", "não tenho", "nao tenho", "desconhecido", "não informado", "nao informado"]):
                val = "desconhecido"
            data["tamanho"] = val
        elif "produto" in low:
            data["produto"] = ans
        elif "estrutura" in low:
            data["estrutura"] = ans
        elif "cultivo" in low:
            data["cultivo"] = ans
        elif "muda" in low:
            data["muda_sem_cultivo"] = ans
        if _is_lead_intent(ans) and not data.get("need"):
            data["need"] = ans

    if last_q:
        if _is_confusion(text):
            hint = _clarify_for_question(last_q)
            return f"{hint}"
        _map_answer(last_q, text)
        extra = _extract_fields(text)
        for k, v in extra.items():
            if not data.get(k):
                data[k] = v
        
        # Se a última pergunta foi sobre interesse, salva a resposta
        if "interesse" in (last_q or "").lower() or "como posso te ajudar" in (last_q or "").lower():
            data["interesse_cliente"] = text
            data["interesse_coletado"] = True
        
        lead_data_by_contact[contact_id] = {"sector": sess.get("sector"), "data": data}
        def _is_greeting_text(t: str) -> bool:
            low = (t or "").strip().lower()
            return low in ["oi", "ola", "olá", "bom dia", "boa tarde", "boa noite", "hey", "eae", "salve"]
        if "nome" in (last_q or "").lower():
            if _is_greeting_text(text):
                data.pop("Contato", None)
                q = "Qual é seu nome?"
                sess["last_question"] = q
                sess["pending_questions"] = [q]
                return q

    if not data.get("Contato"):
        q = "Qual é seu nome?"
        sess["last_question"] = q
        sess["pending_questions"] = [q]
        return q

    if not (data.get("city") or data.get("localizacao")):
        q = "Qual a cidade?"
        sess["last_question"] = q
        sess["pending_questions"] = [q]
        return f"Perfeito! E {q}"
    
    # Após coletar nome e cidade, faz apresentação da Silicon e pergunta interesse
    if data.get("Contato") and (data.get("city") or data.get("localizacao")) and not data.get("interesse_coletado"):
        nome = data.get("Contato")
        cidade = data.get("city") or data.get("localizacao")
        sess["data"]["interesse_coletado"] = True  # Marca que já fez apresentação
        apresentacao = f"Prazer, {nome}! A Silicon é especialista em iluminação LED profissional para grandes projetos, como indústrias, estádios e iluminação pública, além de usinas solares fotovoltaicas de grande porte. Já iluminamos vários estádios e grandes indústrias no Brasil. Qual seria seu interesse na Silicon? Como posso te ajudar?"
        sess["last_question"] = "Qual seria seu interesse na Silicon? Como posso te ajudar?"
        sess["pending_questions"] = ["Qual seria seu interesse na Silicon? Como posso te ajudar?"]
        return apresentacao

    need_q = "Me conta, por favor, em poucas palavras o que você precisa?"
    low_now = (text or "").lower()
    price_intent_now = any(k in low_now for k in ["preço", "preco", "orçamento", "orcamento", "cotação", "cotacao"])
    schedule_intent_now = any(k in low_now for k in ["agendar", "reunião", "reuniao", "horário", "horario", "sugerir", "sugira", "sugestao", "sugestão"])

    if not sess.get("sector"):
        s_detected = _sector_from_text(text)
        if s_detected:
            sess["sector"] = s_detected

    sector = sess.get("sector")

    required = []
    if not (data.get("city") or data.get("localizacao")):
        required.append("Qual a cidade?")
    # Dados mínimos para CRM
    if not data.get("Contato"):
        required.append("Qual é seu nome completo?")
    if not data.get("email"):
        required.append("Qual é seu e-mail?")
    # Telefone: não pergunta obrigatoriamente, pois já está falando pelo WhatsApp
    # Apenas confirma se é o mesmo número se não tiver coletado ainda
    if not data.get("phone") and not data.get("telefone"):
        # Usa o contact_id como telefone (já está no WhatsApp)
        contact_id_clean = contact_id.replace("55", "").replace("+", "").replace("-", "").replace(" ", "")
        if contact_id_clean and len(contact_id_clean) >= 10:
            data["phone"] = contact_id_clean
            data["telefone"] = contact_id_clean
            print(f"[FLUXO] Telefone extraído do contact_id: {contact_id_clean}")
    if not data.get("empresa"):
        required.append("Qual é o nome da empresa?")
    if sector:
        for q in _questions_for_sector(sector):
            if not data.get(q):
                required.append(q)

    if schedule_intent_now and required:
        q = required[0]
        sess["last_question"] = q
        sess["pending_questions"] = [q]
        pref = (
            "Vamos agendar sim. Antes, vou te fazer algumas perguntas rápidas para prosseguir com o agendamento: "
            if len(required) > 1
            else "Vamos agendar sim. Antes, preciso de uma informação rápida para prosseguir com o agendamento: "
        )
        pi = _product_info_snippet(text) if _is_product_inquiry(text) else ""
        return f"{(pi + ' ') if pi else ''}{pref}{q}"

    if sector == "cidades":
        if (re.search(r"\bip\b", low_now) or any(k in low_now for k in ["iluminação pública", "iluminacao publica", "via pública", "via publica", "rua"])):
            pass

    if price_intent_now and sector == "industrial" and any(x in low_now for x in ["solar", "fotovolta", "usina", "gd", "fotovoltaica"]):
        # Antes de agendar, coleta mínimos do CRM se faltarem
        q = None
        if not data.get("Contato"):
            q = "Qual é seu nome completo?"
        elif not data.get("email"):
            q = "Qual é seu e-mail?"
        # Telefone: não pergunta, usa o contact_id (já está no WhatsApp)
        elif not data.get("phone") and not data.get("telefone"):
            contact_id_clean = contact_id.replace("55", "").replace("+", "").replace("-", "").replace(" ", "")
            if contact_id_clean and len(contact_id_clean) >= 10:
                data["phone"] = contact_id_clean
                data["telefone"] = contact_id_clean
                print(f"[FLUXO] Telefone extraído do contact_id: {contact_id_clean}")
        if not data.get("empresa"):
            q = "Qual é o nome da empresa?"
        if q:
            sess["last_question"] = q
            sess["pending_questions"] = [q]
            return q
        return _start_scheduling(contact_id, sector)

    # CRÍTICO: Sempre verifica empresa ANTES de outras perguntas do setor
    if sector and not data.get("empresa") and not data.get("company"):
        sess["last_question"] = "Qual é o nome da empresa?"
        sess["pending_questions"] = ["Qual é o nome da empresa?"]
        return "Qual é o nome da empresa?"
    
    if sector:
        for q in _questions_for_sector(sector):
            if not data.get(q):
                sess["last_question"] = q
                sess["pending_questions"] = [q]
                pi = _product_info_snippet(text) if _is_product_inquiry(text) else ""
                return f"{(pi + ' ') if pi else ''}{q}"

    if (sess.get("last_question") or "").strip().lower() == need_q.lower():
        data["need"] = text
        low_need = (text or "").lower()
        price_intent = any(k in low_need for k in ["preço", "preco", "orçamento", "orcamento", "cotação", "cotacao"])
        project_intent = any(k in low_need for k in ["projeto", "luminotécnico", "luminotecnico"])
        lack_info_now = any(k in low_need for k in ["não tenho", "nao tenho", "não sei", "nao sei", "sem informação", "sem informacao", "sem dados"]) 
        info = _product_info_snippet(text) if _is_product_inquiry(text) else ""
        if price_intent or project_intent:
            req = []
            if not (data.get("city") or data.get("localizacao")):
                req.append("Qual a cidade?")
            # CRM mínimos
            if not data.get("Contato"):
                req.append("Qual é seu nome completo?")
            if not data.get("email"):
                req.append("Qual é seu e-mail?")
            # Telefone: não pergunta, usa o contact_id (já está no WhatsApp)
            if not data.get("phone") and not data.get("telefone"):
                contact_id_clean = contact_id.replace("55", "").replace("+", "").replace("-", "").replace(" ", "")
                if contact_id_clean and len(contact_id_clean) >= 10:
                    data["phone"] = contact_id_clean
                    data["telefone"] = contact_id_clean
                    print(f"[FLUXO] Telefone extraído do contact_id: {contact_id_clean}")
            if not data.get("empresa"):
                req.append("Qual é o nome da empresa?")
            if sector:
                for q in _questions_for_sector(sector):
                    if not data.get(q):
                        req.append(q)
            else:
                req.append("Qual o tipo de lugar?")
            if req:
                q = req[0]
                sess["last_question"] = q
                sess["pending_questions"] = [q]
                return f"{info} {q}" if info else q
            return _start_scheduling(contact_id, sector)
        q = "Quer falar com nosso vendedor? Posso sugerir um horário pra você."
        sess["last_question"] = q
        sess["pending_questions"] = [q]
        return f"Perfeito! {info} {q}"

    if sector and not required:
        ddd = _extract_ddd(data.get("from"))
        state = data.get("state")
        seller = _route_seller(ddd, state, sector)
        sector_low = (sector or "").lower()
        pd_owner = seller.get("pipedrive_user_id")
        summary = _summarize_data({"Setor": sector, **data})
        if sector_low == "cidades":
            try:
                crm.create_person_and_deal_pipedrive({
                    "contact_name": data.get("Contato") or data.get("segmento") or None,
                    "email": data.get("email"),
                    "phone": data.get("phone"),
                    "sector": sector,
                    "company": data.get("empresa") or None,
                    "source": data.get("source"),
                    "summary": summary,
                }, owner_id=pd_owner) if pd_owner is not None else None
            except Exception:
                pass
        else:
            try:
                lead_data = _prepare_salesforce_data(data, sector)
                summary_comment = f"Resumo da conversa via WhatsApp:\n\n{summary}"
                lid = crm.create_lead_salesforce(
                    lead_data,
                    owner_id=seller.get("salesforce_user_id"),
                    sector=sector,
                    summary=summary_comment,
                )
                if lid:
                    salesforce_leads_by_contact[contact_id] = {"id": lid, "link": _build_sf_lead_link(lid)}
            except Exception:
                pass

        slack_id = seller.get("slack_user_id")
        try:
            if slack_id:
                # Para cidades: Pipedrive, para outros: Salesforce
                sf_link = ""
                pipedrive_link = ""
                if sector_low == "cidades":
                    pipedrive_link = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
                else:
                    sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
                msg = _build_slack_message(
                    summary=summary,
                    scheduling_success=False,
                    created_event=None,
                    start_dt_scheduled=None,
                    reuniao_urgente=False,
                    cliente_nao_quer_reuniao=False,
                    sf_link=sf_link,
                    pipedrive_link=pipedrive_link
                )
                slack_notify.notify_user(slack_id, msg)
        except Exception:
            pass

        lead_data_by_contact[contact_id] = {"sector": sector, "data": data}
        when_msg = "Quer que eu já agende uma conversa com o vendedor? Se sim, me diga um dia/horário que te fique bom."
        return f"Maravilha! Registrei seus dados e encaminhei ao time certo. {when_msg}"

    q = "Qual o tipo de lugar?"
    sess["last_question"] = q
    sess["pending_questions"] = [q]
    return f"Perfeito! {q}"

    # Última pergunta respondida
    ddd = _extract_ddd(data.get("from"))
    state = data.get("state")
    seller = _route_seller(ddd, state, sess.get("sector"))

    # CRM
    sector = (sess.get("sector") or "").lower()
    pd_owner = seller.get("pipedrive_user_id")
    summary = _summarize_data({"Setor": sess.get("sector"), **data})
    if sector == "cidades":
        try:
            crm.create_person_and_deal_pipedrive({
                "contact_name": data.get("Contato") or data.get("segmento") or None,
                "email": data.get("email"),
                "phone": data.get("phone"),
                "sector": sess.get("sector"),
                "company": data.get("empresa") or None,
                "source": data.get("source"),
                "summary": summary,
            }, owner_id=pd_owner) if pd_owner is not None else None
        except Exception:
            pass
    else:
        try:
            lead_data = _prepare_salesforce_data(data, sess.get("sector"))
            
            # Verifica se já existe lead para este contato (Inbound Mode)
            existing_lead = salesforce_leads_by_contact.get(contact_id)
            if existing_lead and existing_lead.get("id"):
                # Modo Inbound: Atualiza lead existente
                lid = existing_lead.get("id")
                print(f"[CRM] Modo Inbound: Atualizando lead existente {lid}")
                crm.update_lead_salesforce(lid, lead_data, sector=sess.get("sector"))
            else:
                # Modo Online: Cria novo lead
                summary_comment = f"Resumo da conversa via WhatsApp:\n\n{summary}"
                lid = crm.create_lead_salesforce(
                    lead_data,
                    owner_id=seller.get("salesforce_user_id"),
                    sector=sess.get("sector"),
                    summary=summary_comment,
                )
                if lid:
                    salesforce_leads_by_contact[contact_id] = {"id": lid, "link": _build_sf_lead_link(lid)}
        except Exception:
            pass

    # Slack
    slack_id = seller.get("slack_user_id")
    try:
        if slack_id:
            # Para cidades: Pipedrive, para outros: Salesforce
            sf_link = ""
            pipedrive_link = ""
            if sector == "cidades":
                pipedrive_link = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
            else:
                sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
            msg = _build_slack_message(
                summary=summary,
                scheduling_success=False,
                created_event=None,
                start_dt_scheduled=None,
                reuniao_urgente=False,
                cliente_nao_quer_reuniao=False,
                sf_link=sf_link,
                pipedrive_link=pipedrive_link
            )
            slack_notify.notify_user(slack_id, msg)
    except Exception:
        pass

    lead_data_by_contact[contact_id] = {"sector": sess.get("sector"), "data": data}
    when_msg = "Quer que eu já agende uma conversa com o vendedor? Se sim, me diga um dia/horário que te fique bom."
    return f"Maravilha! Registrei seus dados e encaminhei ao time certo. {when_msg}"

def _is_lead_intent(text: str) -> bool:
    low = text.lower()
    # Focar em intenção explícita de orçamento/proposta, sem ativar por palavras genéricas.
    orçamento_terms = ["orçamento", "orcamento", "preço", "preco", "cotação", "cotacao", "proposta", "budget"]
    return any(kw in low for kw in orçamento_terms) and not any(
        kw in low for kw in ["agendar", "reunião", "agenda", "calendar"]
    )


JOB_INTEREST_KEYWORDS = [
    "vaga",
    "vagas",
    "candidatar",
    "me candidatei",
    "me candidatar",
    "candidatura",
    "curriculo",
    "currículo",
    "contratação",
    "contratacao",
    "quero trabalhar",
    "trabalhar com vocês",
    "trabalhar com voces",
    "trabalhar na silicon",
    "trabalhar na empresa",
    "como trabalhar",
    "trabalhe conosco",
    "oportunidades",
    "enviar currículo",
    "enviar curriculo",
]

RH_FOLLOWUP_KEYWORDS = [
    "já me candidatei",
    "ja me candidatei",
    "já enviei currículo",
    "ja enviei curriculo",
    "já mandei currículo",
    "ja mandei curriculo",
    "já mandei email",
    "ja mandei email",
    "já enviei email",
    "ja enviei email",
    "sem retorno",
    "não tive retorno",
    "nao tive retorno",
    "não obtive retorno",
    "nao obtive retorno",
    "falar com rh",
    "falar com o rh",
    "preciso falar com rh",
    "preciso do rh",
    "serviços de rh",
    "servicos de rh",
    "contato do rh",
    "rh vai me responder",
    "não tive resposta",
    "nao tive resposta",
    "email não existe",
    "email nao existe",
    "não responderam",
    "nao responderam",
]

JOB_INTEREST_RESPONSE = (
    f"As candidaturas da Silicon são feitas exclusivamente por aqui: {INHIRE_JOBS_URL}"
)

RH_FOLLOWUP_RESPONSE = (
    "Se você já se candidatou e está sem retorno, fale com support@example.com para suporte no processo."
)

AFTER_SALES_RESPONSE = (
    "Entendi. Como esse caso é de pós-venda / produto já instalado, peço que entre em contato com o nosso pós-venda "
    "pelo numero configurado para esse fluxo. Qualquer duvida, e so me chamar."
)

PURCHASING_FOLLOWUP_RESPONSE = (
    "Entendi. Registrei seu pedido de retorno com o time responsável por compras. "
    "Se preferir, você também pode reenviar os detalhes para procurement@example.com."
)

UNKNOWN_NAME_ROUTE_RESPONSE = (
    "Consigo te direcionar certinho. Esse nome não está no meu mapeamento automático. "
    "Você pode me confirmar o setor: industrial, esportivo, cidades, usinas, grow, compras ou pós-vendas?"
)


def _text_contains_keywords(text: str, keywords: List[str]) -> bool:
    low = (text or "").lower()
    return any(kw in low for kw in keywords)


def _normalize_text_key(text: str) -> str:
    raw = str(text or "").strip().lower()
    if not raw:
        return ""
    norm = unicodedata.normalize("NFD", raw)
    norm = "".join(ch for ch in norm if unicodedata.category(ch) != "Mn")
    norm = re.sub(r"[^a-z0-9\s]", " ", norm)
    norm = re.sub(r"\s+", " ", norm).strip()
    return norm


def _known_seller_names() -> set:
    names = set()
    routing = ROUTE_CFG.get("routing", {}) or {}
    default_seller = routing.get("defaultSeller") or {}
    if isinstance(default_seller, dict):
        name = _normalize_text_key(default_seller.get("name"))
        if name:
            names.add(name)
    for rule in routing.get("rules", []) or []:
        seller = (rule or {}).get("seller") or {}
        if isinstance(seller, dict):
            name = _normalize_text_key(seller.get("name"))
            if name:
                names.add(name)
    return names


def _extract_requested_person_name(text: str) -> str:
    raw = str(text or "").strip()
    if not raw:
        return ""
    patterns = [
        r"(?i)\b(?:falar|falo|conversar|conecto|conectar|passar contato|passar para|encaminhar)\s+com\s+(?:o|a)?\s*([a-zà-ÿ][a-zà-ÿ\s'\-]{1,50})",
        r"(?i)\b(?:contato|telefone|whatsapp|email)\s+do\s+(?:o|a)?\s*([a-zà-ÿ][a-zà-ÿ\s'\-]{1,50})",
        r"(?i)\b(?:procuro|procurar)\s+(?:o|a)?\s*([a-zà-ÿ][a-zà-ÿ\s'\-]{1,50})",
    ]
    for pattern in patterns:
        m = re.search(pattern, raw)
        if not m:
            continue
        candidate = re.split(r"[\.,;\n\?\!]", m.group(1))[0].strip()
        if not candidate:
            continue
        tokens = [t for t in candidate.split() if t]
        if not tokens:
            continue
        if len(tokens) > 4:
            tokens = tokens[:4]
        return " ".join(tokens).strip()
    return ""


def _build_unknown_name_route_slack_message(contact_id: str, requested_name: str, user_text: str) -> str:
    info = _gather_lead_contact_info(contact_id)
    lines = [
        "[VALIDACAO_NOME] Pedido de contato por nome não mapeado",
        f"Contato ID: {contact_id}",
        f"Nome solicitado pelo cliente: {requested_name}",
    ]
    if info.get("name"):
        lines.append(f"Nome do lead: {info['name']}")
    if info.get("phone"):
        lines.append(f"Telefone/WhatsApp: {info['phone']}")
    if info.get("company"):
        lines.append(f"Empresa: {info['company']}")
    lines.extend([
        "",
        "Mensagem do cliente:",
        user_text or "Sem mensagem registrada",
        "",
        "Ação esperada: validar se o nome pertence a um responsável interno e orientar o roteamento.",
    ])
    return "\n".join(lines)


def _notify_unknown_name_route_gaby(contact_id: str, requested_name: str, user_text: str) -> None:
    if name_validation_notifications_sent.get(contact_id):
        return
    msg = _build_unknown_name_route_slack_message(contact_id, requested_name, user_text)
    try:
        slack_notify.notify_user(REVIEWER_SLACK_USER_ID, msg)
    except Exception as exc:
        safe_print(f"[NAME_ROUTE] [ERRO] Falha ao notificar Internal Reviewer: {exc}")
    name_validation_notifications_sent[contact_id] = True


def _handle_named_contact_route(contact_id: str, user_text: str) -> Optional[str]:
    requested_name = _extract_requested_person_name(user_text)
    if not requested_name:
        return None

    normalized_name = _normalize_text_key(requested_name)
    known_sellers = _known_seller_names()

    if "elaine" in normalized_name:
        safe_print(f"[NAME_ROUTE] Purchasing Contact detectada para {contact_id} -> compras")
        return PURCHASING_RESPONSE

    if "victor scarssi" in normalized_name or ("victor" in normalized_name and "scarssi" in normalized_name):
        safe_print(f"[NAME_ROUTE] After-sales Contact detectado para {contact_id} -> pos-vendas")
        _notify_after_sales_victor(contact_id, user_text)
        return _build_after_sales_reply()

    if normalized_name in known_sellers:
        safe_print(f"[NAME_ROUTE] Nome de vendedor conhecido ({requested_name}) para {contact_id} -> fluxo padrão")
        return None

    safe_print(f"[NAME_ROUTE] Nome não mapeado ({requested_name}) para {contact_id} -> validação Internal Reviewer")
    _notify_unknown_name_route_gaby(contact_id, requested_name, user_text)
    return UNKNOWN_NAME_ROUTE_RESPONSE


def _is_job_interest(text: str) -> bool:
    return _text_contains_keywords(text, JOB_INTEREST_KEYWORDS)


def _is_rh_followup(text: str) -> bool:
    low = (text or "").lower()
    if not _text_contains_keywords(low, RH_FOLLOWUP_KEYWORDS):
        return False
    rh_context_keywords = [
        "rh",
        "vaga",
        "vagas",
        "curriculo",
        "currículo",
        "candidatar",
        "candidatura",
        "trabalhar",
        "trabalhe conosco",
    ]
    return _text_contains_keywords(low, rh_context_keywords) or _is_job_interest(low)


RH_SERVICE_OFFER_RESPONSE = (
    "Agradecemos o contato e a proposta para o RH. Vamos conversar internamente e, "
    "se fizer sentido, contataremos voces de volta."
)

PURCHASING_RESPONSE = (
    "Para cadastro de fornecedor, prestação de serviço, locação e parcerias de instalação, "
    "o contato é procurement@example.com. Se quiser, envie por lá o CNPJ, a região de atendimento "
    "e o escopo dos serviços."
)

SUPPLIER_OUTREACH_RESPONSE = PURCHASING_RESPONSE

RH_SERVICE_OFFER_KEYWORDS = [
    "proposta de sistema para o rh",
    "sistema para o rh",
    "servicos para rh",
    "servicos de rh",
]

PURCHASING_KEYWORDS = [
    "setor de compras",
    "contato do setor de compras",
    "contato de compras",
    "email de compras",
    "e-mail de compras",
    "procurement@example.com",
    "email compras",
    "e-mail compras",
]

PURCHASING_FOLLOWUP_KEYWORDS = [
    "cotação",
    "cotacao",
    "cotações",
    "cotacoes",
    "orçamento",
    "orcamento",
    "cadastro de fornecedor",
    "support@example.com",
    "sem retorno",
    "não tive retorno",
    "nao tive retorno",
    "não tive resposta",
    "nao tive resposta",
    "cobrei",
    "mandei",
    "enviei",
    "preciso da resposta",
    "consegue verificar",
]


def _is_rh_service_offer(text: str) -> bool:
    return _text_contains_keywords(text, RH_SERVICE_OFFER_KEYWORDS)


def _is_purchasing_request(text: str) -> bool:
    low = (text or "").lower()
    return _text_contains_keywords(low, PURCHASING_KEYWORDS)


def _is_supplier_outreach(text: str) -> bool:
    low = (text or "").lower()
    direct_purchase_terms = [
        "setor de compras",
        "contato do setor de compras",
        "contato de compras",
        "email de compras",
        "e-mail de compras",
        "departamento de compras",
        "gerente de compras",
        "procurement",
        "prestação de serviço",
        "prestacao de servico",
        "prestador de serviço",
        "prestador de servico",
        "parceria de instalação",
        "parceria de instalacao",
        "terceirizada",
        "terceirizado",
        "equipe de instalação própria ou terceirizada",
        "equipe de instalacao propria ou terceirizada",
    ]
    supplier_identity_terms = [
        "fabricante",
        "fornecedor",
        "fábrica",
        "fabrica",
        "distribuidor",
        "representante comercial",
        "responsável pelo sdr",
        "responsavel pelo sdr",
        "sou da empresa",
        "somos da empresa",
        "trabalhamos com kits solares",
        "fabricamos",
        "vendemos para cnpj",
        "vendas apenas por cnpj",
        "backlog",
        "demanda de consumidores",
        "engenheiro eletricista",
        "possuo cnpj",
        "tenho cnpj",
        "busca de serviços",
        "busca de servicos",
        "procuro serviços",
        "procuro servicos",
        "prestar serviço",
        "prestar servico",
        "instalação",
        "instalacao",
        "automação",
        "automacao",
        "controle",
    ]
    commercial_pitch_terms = [
        "gostaria de apresentar",
        "apresentar nossas soluções",
        "apresentar melhor nossas soluções",
        "agendarmos uma call",
        "agendar uma call",
        "agendar uma reunião",
        "agendar uma visita",
        "entender as suas necessidades",
        "com qual",
        "quem cuida dessa parte",
        "quem é o responsável",
        "quem e o responsavel",
        "time de projetos",
        "diretor ou o time de projetos",
        "vocês se abastecem",
        "silicon a besoin",
        "s'approvisionner",
        "vocês tem equipe",
        "voces tem equipe",
        "vocês têm equipe",
        "tem equipe própria",
        "tem equipe propria",
        "trabalho a anos no ramo",
        "trabalho há anos no ramo",
    ]
    customer_intent_terms = [
        "quero um orçamento",
        "gostaria de um orçamento",
        "preciso de um orçamento",
        "quero comprar",
        "tenho um projeto",
        "preciso de iluminação",
        "preciso de energia solar",
    ]

    if any(term in low for term in customer_intent_terms):
        return False
    if any(term in low for term in direct_purchase_terms):
        return True
    supplier_signal_count = sum(1 for term in supplier_identity_terms if term in low)
    pitch_signal_count = sum(1 for term in commercial_pitch_terms if term in low)
    return (supplier_signal_count >= 1 and pitch_signal_count >= 1) or supplier_signal_count >= 2


def _is_purchasing_followup(text: str) -> bool:
    low = (text or "").lower()
    followup_terms = [
        "sem retorno",
        "não tive retorno",
        "nao tive retorno",
        "não tive resposta",
        "nao tive resposta",
        "cobrei",
        "mandei",
        "enviei",
        "preciso da resposta",
        "consegue verificar",
        "já enviei",
        "ja enviei",
        "já mandei",
        "ja mandei",
    ]
    purchasing_context_terms = [
        "compras",
        "fornecedor",
        "cadastro de fornecedor",
        "support@example.com",
        "cotação",
        "cotacao",
        "cotações",
        "cotacoes",
        "orçamento",
        "orcamento",
        "proposta",
    ]
    sales_lead_terms = [
        "solar",
        "energia",
        "fotovolta",
        "usina",
        "responsável",
        "responsavel",
        "consultor",
        "reunião",
        "reuniao",
    ]
    if any(term in low for term in sales_lead_terms):
        return False
    if not any(term in low for term in followup_terms):
        return False
    if not any(term in low for term in purchasing_context_terms):
        return False
    return _text_contains_keywords(low, PURCHASING_FOLLOWUP_KEYWORDS)


AFTER_SALES_KEYWORDS = [
    "pós venda",
    "pos venda",
    "pós-venda",
    "pos-venda",
    "garantia",
    "reparo",
    "conserto",
    "assistência",
    "assistencia",
    "manutenção",
    "manutencao",
    "queimado",
    "queimados",
    "estragado",
    "estragados",
    "defeito",
    "defeituoso",
    "produto instalado",
    "produtos instalados",
    "obra implantada",
    "já temos produtos",
    "ja temos produtos",
    "alguns queimaram",
    "tem reparo",
]

AFTER_SALES_CONTEXT_KEYWORDS = [
    "silicon no nosso",
    "produto de vcs",
    "produto de vocês",
    "produto da silicon",
    "produtos da silicon",
    "estádio",
    "estadio",
    "obra",
    "substituir",
    "trocar",
    "manutenção",
    "manutencao",
]


def _is_after_sales_request(text: str, history: List[Dict[str, str]]) -> bool:
    low = (text or "").lower()
    if not low:
        return False
    if any(keyword in low for keyword in AFTER_SALES_KEYWORDS):
        return True

    context_text = " ".join(
        str(msg.get("content", ""))
        for msg in (history or [])[-8:]
        if isinstance(msg, dict)
    ).lower()

    repair_terms = ["queim", "estragad", "defeito", "reparo", "conserto", "substitu", "trocar"]
    installed_terms = ["já temos", "ja temos", "instalad", "obra", "estádio", "estadio", "produto", "silicon"]
    if any(term in low for term in repair_terms) and any(term in low or term in context_text for term in installed_terms):
        return True
    if any(keyword in low for keyword in AFTER_SALES_CONTEXT_KEYWORDS) and any(term in low for term in repair_terms):
        return True
    return False


def _build_after_sales_reply() -> str:
    return AFTER_SALES_RESPONSE


def _build_after_sales_victor_message(contact_id: str, user_text: str) -> str:
    info = _gather_lead_contact_info(contact_id)
    lead_record = lead_data_by_contact.get(contact_id) or {}
    data_fields = lead_record.get("data") if isinstance(lead_record, dict) and "data" in lead_record else lead_record
    summary = _summarize_data(data_fields if isinstance(data_fields, dict) else {})
    lines = [
        "Novo caso de pós-venda",
        f"Contato: {contact_id}",
    ]
    if info.get("name"):
        lines.append(f"Nome: {info['name']}")
    if info.get("company"):
        lines.append(f"Empresa: {info['company']}")
    if info.get("phone"):
        lines.append(f"Telefone: {info['phone']}")
    if summary:
        lines.extend(["", "Resumo:", summary])
    lines.extend([
        "",
        "Última mensagem do cliente:",
        user_text or "Sem mensagem registrada",
        "",
        "Origem: WhatsApp / Íris",
    ])
    return "\n".join(lines)


def _notify_after_sales_victor(contact_id: str, user_text: str) -> bool:
    message = _build_after_sales_victor_message(contact_id, user_text)
    try:
        response = requests.post(
            "http://127.0.0.1:3000/send-message",
            json={
                "phone": AFTER_SALES_CONTACT_PHONE,
                "message": message,
                "manual_lock": False,
            },
            timeout=20,
        )
        if response.ok:
            safe_print(f"[AFTER_SALES] [OK] Contato de pos-venda notificado para {contact_id}")
            return True
        safe_print(f"[AFTER_SALES] [ERRO] Falha ao notificar contato de pos-venda: status={response.status_code} body={response.text[:200]}")
    except Exception as exc:
        safe_print(f"[AFTER_SALES] [ERRO] Excecao ao notificar contato de pos-venda: {exc}")
    return False


def _has_basic_scheduling_data(lead_data: Dict[str, Any], sector: Optional[str]) -> bool:
    lead_data = lead_data or {}
    sector_low = (sector or "").lower()
    nome = lead_data.get("nome") or lead_data.get("Contato")
    email = lead_data.get("email")
    cidade = lead_data.get("cidade") or lead_data.get("city") or lead_data.get("localidade")
    empresa = lead_data.get("empresa") or lead_data.get("company")
    if sector_low == "cidades":
        return bool(sector and nome and email and cidade)
    return bool(sector and nome and email and cidade and empresa)


def _value_is_negative(value: Any) -> bool:
    if value is None:
        return False
    low = str(value).strip().lower()
    if not low:
        return False
    negative_patterns = [
        r"\bn[aã]o tenho\b",
        r"\bn[aã]o tem\b",
        r"\bn[aã]o possui\b",
        r"\bsem\b",
        r"\bnenhum[a]?\b",
    ]
    if any(re.search(pattern, low) for pattern in negative_patterns):
        return True
    positive_terms = ["sim", "tenho", "possuo", "próprio", "proprio", "externo", "banco", "financiamento", "telhado", "terreno", "terra"]
    return False if any(term in low for term in positive_terms) else False


def _usinas_investment_disqualified(lead_data: Dict[str, Any], sector: Optional[str]) -> bool:
    if (sector or "").lower() != "usinas":
        return False
    lead_data = lead_data or {}
    area_value = lead_data.get("tipo_area") or lead_data.get("area_disponivel") or lead_data.get("area")
    capital_value = lead_data.get("capital_proprio_ou_externo") or lead_data.get("capital")
    if area_value is None or capital_value is None:
        return False
    return _value_is_negative(area_value) and _value_is_negative(capital_value)


def _get_last_assistant_message(contact_id: str) -> str:
    history = conversation_history.get(contact_id) or []
    for msg in reversed(history):
        if msg.get("role") == "assistant":
            return str(msg.get("content") or "")
    return ""


def _recover_proposed_slots_from_history(
    contact_id: str,
    duration_minutes: int = 30,
    timezone_name: str = "America/Sao_Paulo",
) -> List[Dict[str, datetime]]:
    assistant_msg = _get_last_assistant_message(contact_id)
    if not assistant_msg:
        return []

    slot_pattern = re.compile(
        r"^\s*\d+\.\s+[^\n(]*\((\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\)\s+às\s+(\d{1,2}):(\d{2})\s*$",
        re.IGNORECASE,
    )
    tzinfo = _get_tzinfo(timezone_name or "America/Sao_Paulo")
    now = datetime.now(tzinfo)
    recovered: List[Dict[str, datetime]] = []

    for line in assistant_msg.splitlines():
        match = slot_pattern.match(line.strip())
        if not match:
            continue
        day = int(match.group(1))
        month = int(match.group(2))
        year_raw = match.group(3)
        hour = int(match.group(4))
        minute = int(match.group(5))
        if year_raw:
            year = int(year_raw) if len(year_raw) == 4 else 2000 + int(year_raw)
        else:
            year = now.year
        try:
            start_dt = datetime(year, month, day, hour, minute, tzinfo=tzinfo)
        except ValueError:
            continue
        if start_dt < now - timedelta(days=1):
            try:
                start_dt = datetime(year + 1, month, day, hour, minute, tzinfo=tzinfo)
            except ValueError:
                continue
        recovered.append({
            "start": start_dt,
            "end": start_dt + timedelta(minutes=duration_minutes),
        })
        if len(recovered) >= 3:
            break

    return recovered


def _capture_company_and_ask_city(contact_id: str, user_text: str, sector: Optional[str]) -> Optional[str]:
    if (sector or "").lower() == "cidades":
        return None

    last_assistant_msg = _get_last_assistant_message(contact_id).lower()
    if "nome da empresa" not in last_assistant_msg:
        return None

    candidate = (user_text or "").strip()
    if not candidate:
        return None
    if re.search(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b", candidate):
        return None
    if re.search(r"\b\d{1,2}\b", candidate) and len(candidate.split()) <= 2:
        return None
    if "?" in candidate:
        return None

    lead_record = lead_data_by_contact.get(contact_id) or {}
    if isinstance(lead_record, dict) and "data" in lead_record:
        data = dict(lead_record.get("data") or {})
        sector_value = lead_record.get("sector") or sector
    else:
        data = dict(lead_record or {})
        sector_value = sector or data.get("setor")

    if data.get("cidade") or data.get("city"):
        return None

    data["empresa"] = data.get("empresa") or data.get("company") or candidate
    if isinstance(lead_record, dict) and "data" in lead_record:
        lead_data_by_contact[contact_id] = {"sector": sector_value, "data": data}
    else:
        data["setor"] = sector_value
        lead_data_by_contact[contact_id] = data

    empresa = data.get("empresa") or candidate
    return f"Perfeito, {empresa}. De qual cidade é a empresa ou o projeto?"


def _gather_lead_contact_info(contact_id: str) -> Dict[str, Optional[str]]:
    record = lead_data_by_contact.get(contact_id) or {}
    data = record.get("data") if isinstance(record, dict) and "data" in record else record
    if not isinstance(data, dict):
        data = {}
    return {
        "name": data.get("Contato") or data.get("nome"),
        "email": data.get("email"),
        "phone": data.get("phone") or data.get("telefone"),
        "company": data.get("empresa") or data.get("company"),
        "sector": record.get("sector") or data.get("setor"),
    }


def _build_rh_slack_message(contact_id: str, user_text: str) -> str:
    info = _gather_lead_contact_info(contact_id)
    summary_data: Dict[str, Any] = {}
    if info.get("sector"):
        summary_data["Setor"] = info.get("sector")
    lead_record = lead_data_by_contact.get(contact_id) or {}
    data_fields = lead_record.get("data") if isinstance(lead_record, dict) and "data" in lead_record else lead_record
    if isinstance(data_fields, dict):
        summary_data.update(data_fields)
    msg_parts = [
        "[RH] Follow-up sem retorno",
        f"Contato ID: {contact_id}",
    ]
    if info.get("name"):
        msg_parts.append(f"Nome: {info['name']}")
    if info.get("email"):
        msg_parts.append(f"Email: {info['email']}")
    if info.get("phone"):
        msg_parts.append(f"Telefone/WhatsApp: {info['phone']}")
    if info.get("company"):
        msg_parts.append(f"Empresa: {info['company']}")
    if summary_data:
        msg_parts.append("")
        msg_parts.append("*Dados coletados:*")
        msg_parts.append(_summarize_data(summary_data))
    msg_parts.extend(
        [
            "",
            "Última mensagem do cliente:",
            user_text or "Sem mensagem registrada",
            "",
            "Canal oficial para retorno ao candidato: support@example.com.",
        ]
    )
    return "\n".join(msg_parts)


def _build_purchasing_followup_slack_message(contact_id: str, user_text: str) -> str:
    info = _gather_lead_contact_info(contact_id)
    summary_data: Dict[str, Any] = {}
    if info.get("sector"):
        summary_data["Setor"] = info.get("sector")
    lead_record = lead_data_by_contact.get(contact_id) or {}
    data_fields = lead_record.get("data") if isinstance(lead_record, dict) and "data" in lead_record else lead_record
    if isinstance(data_fields, dict):
        summary_data.update(data_fields)
    msg_parts = [
        "[COMPRAS] Follow-up de cotacao sem retorno",
        f"Contato ID: {contact_id}",
    ]
    if info.get("name"):
        msg_parts.append(f"Nome: {info['name']}")
    if info.get("email"):
        msg_parts.append(f"Email: {info['email']}")
    if info.get("phone"):
        msg_parts.append(f"Telefone/WhatsApp: {info['phone']}")
    if info.get("company"):
        msg_parts.append(f"Empresa: {info['company']}")
    if summary_data:
        msg_parts.append("")
        msg_parts.append("*Dados coletados:*")
        msg_parts.append(_summarize_data(summary_data))
    msg_parts.extend(
        [
            "",
            "Ultima mensagem do cliente:",
            user_text or "Sem mensagem registrada",
            "",
            "Acao esperada: validar o ocorrido e seguir o atendimento humano.",
        ]
    )
    return "\n".join(msg_parts)


def _wrap_job_intent_reply(contact_id: str) -> str:
    print(f"[RH] [VAGA] Link enviado para job interest {contact_id}")
    return JOB_INTEREST_RESPONSE


def _wrap_rh_followup_reply(contact_id: str, user_text: str) -> str:
    already = rh_notifications_sent.get(contact_id)
    if not already:
        msg = _build_rh_slack_message(contact_id, user_text)
        try:
            hr_slack_user_id = os.getenv("HR_SLACK_USER_ID", "SLACK_USER_HR")
            print(f"[RH] [SLACK] Notificando {contact_id} via canal interno {hr_slack_user_id}")
            slack_notify.notify_user(hr_slack_user_id, msg)
            print(f"[RH] [SLACK] Notificacao enviada para {hr_slack_user_id}")
        except Exception as exc:
            print(f"[RH] [ERRO] Falha ao notificar RH: {exc}")
        rh_notifications_sent[contact_id] = True
    else:
        print(f"[RH] [SKIP] Already notified for {contact_id}")
    return RH_FOLLOWUP_RESPONSE


def _wrap_purchasing_followup_reply(contact_id: str, user_text: str) -> str:
    already = purchasing_notifications_sent.get(contact_id)
    if not already:
        msg = _build_purchasing_followup_slack_message(contact_id, user_text)
        for slack_user_id in [
            os.getenv("REVIEWER_SLACK_USER_ID", "SLACK_USER_REVIEW"),
            os.getenv("PROCUREMENT_SLACK_USER_ID", "SLACK_USER_PROCUREMENT"),
        ]:
            try:
                print(f"[COMPRAS] [SLACK] Notificando {contact_id} via canal interno {slack_user_id}")
                slack_notify.notify_user(slack_user_id, msg)
            except Exception as exc:
                print(f"[COMPRAS] [ERRO] Falha ao notificar {slack_user_id}: {exc}")
        purchasing_notifications_sent[contact_id] = True
    else:
        print(f"[COMPRAS] [SKIP] Already notified for {contact_id}")
    return PURCHASING_FOLLOWUP_RESPONSE


def _is_direct_question(text: str) -> bool:
    low = (text or "").lower()
    direct_terms = [
        "onde fica", "endereço", "endereco", "localização", "localizacao",
        "site", "telefone", "contato", "horário", "horario", "atendimento"
    ]
    q_starts = ["qual", "como", "por que", "porque", "quando", "onde", "quem", "quanto", "que", "o que", "oq"]
    special = ["bhaskara", "baskara", "fórmula", "formula"]
    if any(t in low for t in direct_terms):
        return True
    if "?" in (text or ""):
        return True
    if any(low.startswith(s) for s in q_starts):
        return True
    if any(s in low for s in special):
        return True
    return False

def _is_allowed_topic(text: str) -> bool:
    low = (text or "").lower()
    sectors = (ROUTE_CFG.get("sectors") or {})
    kws = []
    for _, meta in sectors.items():
        for k in meta.get("keywords", []):
            kws.append((k or "").lower())
    allow = set(kws) | {
        "silicon", "orçamento", "orcamento", "preço", "preco", "cotação", "cotacao",
        "agendar", "reunião", "reuniao", "horário", "horario",
        "led", "luminária", "luminaria", "iluminação", "iluminacao",
        "solar", "fotovolta", "fotovoltaica", "gd", "bess", "grow",
        "vendedor", "consultor", "empresa"
    }
    return any(k in low for k in allow)

def _gentle_follow_up(contact_id: str) -> str:
    sess = lead_sessions.get(contact_id) or {}
    data = sess.get("data", {})
    sector = sess.get("sector")
    if not data.get("Contato"):
        return "Para eu te atender melhor, qual é seu nome, por favor?"
    if not (data.get("city") or data.get("localizacao")):
        return "Para avançar com o orçamento, qual a cidade?"
    if sector:
        for q in _questions_for_sector(sector):
            if not data.get(q):
                return q
    return ""


# Removido: respostas prontas. Perguntas diretas serão encaminhadas ao Assistant (OpenAI) ou ao offline.


def _get_sector_calendar(sector: Optional[str]) -> Dict[str, Any]:
    if sector and sector in SCHED_CFG:
        merged = {**DEFAULT_CFG, **SCHED_CFG[sector]}
        return merged
    return DEFAULT_CFG


def _get_tzinfo(tz_name: str):
    return tz.gettz(tz_name) or tz.gettz("UTC")


def _parse_datetime(text: str, tz_name: str) -> Optional[datetime]:
    print(f"[DATE_DEBUG] Parsing text: '{text}' with tz: '{tz_name}'")
    try:
        low = (text or "").lower()
        tzinfo = _get_tzinfo(tz_name)
        now = datetime.now(tzinfo)
        print(f"[DATE_DEBUG] Current time: {now}")
        base = None

        # Fix: Prioritize explicit numeric dates (DD/MM or DD/MM/YYYY)
        # matches: 14/03, 14-03, 14/03/2026, etc.
        import re
        
        # Debug regex matching
        print(f"[DATE_DEBUG] Regex check on: '{low}'")
        
        # 1. Check for ISO format YYYY-MM-DD first
        # This prevents "2026-01-04" from being matched as "01-04" (Apr 1st) by the DD/MM regex
        m_iso = re.search(r"\b(\d{4})[/-](\d{1,2})[/-](\d{1,2})\b", low)
        if m_iso:
            print(f"[DATE_DEBUG] Matched ISO: {m_iso.groups()}")
            year = int(m_iso.group(1))
            month = int(m_iso.group(2))
            day = int(m_iso.group(3))
            base = datetime(year, month, day, tzinfo=tzinfo)
        else:
            # 2. Check for DD/MM or DD/MM/YYYY with separators /, -, or .
            # Also supports "dia X" logic
            
            # Regex for explicit date: DD/MM or DD.MM or DD-MM
            # Updated regex to be more robust
            date_pattern = r"\b(\d{1,2})[./-](\d{1,2})(?:[./-](\d{2,4}))?\b"
            m_date = re.search(date_pattern, low)
            
            # Regex for "dia X"
            m_day_only = re.search(r"\bdia\s+(\d{1,2})\b", low)
            
            if m_date:
                print(f"[DATE_DEBUG] Matched manual date: {m_date.groups()}")
                day = int(m_date.group(1))
                month = int(m_date.group(2))
                year_str = m_date.group(3)
                
                # Validation: Month must be 1-12
                if 1 <= month <= 12:
                    if year_str:
                        year = int(year_str)
                        if len(year_str) == 2:
                            year += 2000
                    else:
                        year = now.year
                        # Rollover logic: if date matches current year but is in past, move to next year
                        try:
                            target_date = datetime(year, month, day).date()
                            if target_date < now.date():
                                year += 1
                                print(f"[DATE_DEBUG] Date in past, rolling over to next year: {year}")
                        except ValueError:
                            pass # Invalid date handled below
                    
                    try:
                        base = datetime(year, month, day, tzinfo=tzinfo)
                    except ValueError:
                        print(f"[DATE_DEBUG] Invalid date value (e.g. 31/02)")
                        base = None # Invalid date like 31/02
            
            elif m_day_only:
                print(f"[DATE_DEBUG] Matched day only: {m_day_only.groups()}")
                # Handle "dia 5", "dia 25"
                day = int(m_day_only.group(1))
                try:
                    # Try current month
                    candidate = datetime(now.year, now.month, day, tzinfo=tzinfo)
                    if candidate.date() < now.date():
                        # If passed, try next month
                        if now.month == 12:
                            candidate = datetime(now.year + 1, 1, day, tzinfo=tzinfo)
                        else:
                            candidate = datetime(now.year, now.month + 1, day, tzinfo=tzinfo)
                    base = candidate
                except ValueError:
                    # Handle invalid day for month (e.g. day 31 in Feb)
                    # Try next valid month? Or just ignore.
                    base = None

            # Proceed to parse time part from the rest of the text, or use default

        
        # Parse de dias da semana
        weekday_map = {
            'segunda': 0, 'segunda-feira': 0, 'monday': 0,
            'terça': 1, 'terça-feira': 1, 'terca': 1, 'tuesday': 1,
            'quarta': 2, 'quarta-feira': 2, 'wednesday': 2,
            'quinta': 3, 'quinta-feira': 3, 'thursday': 3,
            'sexta': 4, 'sexta-feira': 4, 'friday': 4,
            'sábado': 5, 'sabado': 5, 'saturday': 5,
            'domingo': 6, 'sunday': 6
        }
        
        target_weekday = None
        for day_name, day_num in weekday_map.items():
            if day_name in low:
                target_weekday = day_num
                break
        
        if target_weekday is not None:
            # Calcula dias até o próximo dia da semana
            days_ahead = (target_weekday - now.weekday()) % 7
            if days_ahead == 0:
                days_ahead = 7  # Se for hoje, pega a próxima semana
            base = now + timedelta(days=days_ahead)
        elif any(k in low for k in ["amanhã", "amanha", "tomorrow"]):
            base = now + timedelta(days=1)
        elif any(k in low for k in ["hoje", "today"]):
            # Se pediu "hoje", verifica se ainda há tempo hoje
            # Se já passou do expediente ou não há tempo suficiente, vai para amanhã
            work_start_h, work_start_m = 8, 0  # Default
            work_end_h, work_end_m = 17, 30  # Default
            try:
                # Tenta obter horários de trabalho da sessão se disponível
                # (isso será ajustado quando a sessão estiver disponível)
                pass
            except:
                pass
            # Se ainda há tempo hoje (pelo menos 1 hora antes do fim do expediente), usa hoje
            if now.hour < 16:  # Se for antes das 16h, ainda há tempo para uma reunião de 30min até 17h30
                base = now
            else:
                # Já passou, vai para amanhã
                base = now + timedelta(days=1)
                # Pula finais de semana
                while base.weekday() >= 5:
                    base += timedelta(days=1)
        
        # Parse de horário do dia
        h, m = None, None
        if any(k in low for k in ["de manhã", "de manha", "manhã", "manha", "pela manhã", "pela manha"]):
            h, m = 9, 0
        elif any(k in low for k in ["meio-dia", "meio dia", "12h", "12:00"]):
            h, m = 12, 0
        elif any(k in low for k in ["começo da tarde", "comeco da tarde", "início da tarde", "inicio da tarde"]):
            h, m = 14, 0
        elif any(k in low for k in ["pela tarde", "à tarde", "a tarde", "tarde"]):
            h, m = 15, 0
        elif any(k in low for k in ["fim da tarde", "final da tarde"]):
            h, m = 17, 0
        elif any(k in low for k in ["à noite", "a noite", "noite"]):
            h, m = 19, 0
        
        # Se encontrou dia e horário, retorna
        if base is not None:
            if h is not None:
                dt = base.replace(hour=h, minute=m, second=0, microsecond=0)
                print(f"[DATE_DEBUG] Parsed via manual logic: {dt}")
                return dt
            else:
                # Se não especificou horário, usa 9h da manhã
                dt = base.replace(hour=9, minute=0, second=0, microsecond=0)
                print(f"[DATE_DEBUG] Parsed via manual logic (default time): {dt}")
                return dt
        
        # Tenta parsear com dateparser
        dt = dateparser.parse(text, languages=['pt'], settings={'DATE_ORDER': 'DMY', 'PREFER_DATES_FROM': 'future'})
        if dt is None:
            print(f"[DATE_DEBUG] dateparser returned None")
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=tzinfo)
        else:
            dt = dt.astimezone(tzinfo)
            
        print(f"[DATE_DEBUG] Parsed via dateparser: {dt}")
        return dt
    except Exception as e:
        print(f"[DATE_DEBUG] Exception in _parse_datetime: {e}")
        return None


def _start_scheduling(contact_id: str, sector: Optional[str] = None) -> str:
    cfg = _get_sector_calendar(sector)
    # Tenta resolver o vendedor para obter calendarId mais preciso
    cal_id = cfg["calendarId"]
    try:
        ddd = _extract_ddd(contact_id)
        seller = _route_seller(ddd, None, sector)
        seller_cal = seller.get("calendarId")
        if seller_cal:
            cal_id = seller_cal
        impersonate = seller.get("email") or None
        seller_name = seller.get("name", "nosso consultor")
    except Exception:
        impersonate = None
        seller_name = "nosso consultor"
    scheduling_sessions[contact_id] = {
        "stage": "await_datetime",
        "sector": sector,
        "calendarId": cal_id,
        "timezone": cfg.get("timezone", "America/Sao_Paulo"),
        "duration": int(cfg.get("meetingDurationMinutes", 30)),
        "workStart": cfg.get("workStart", "08:00"),
        "workEnd": cfg.get("workEnd", "17:30"),
        "impersonateEmail": impersonate,
        "seller_name": seller_name,
    }
    return (
        "Legal! Aqui é a Íris. Você tem um dia e horário em mente para falar com nosso vendedor? "
        "Se preferir, eu sugiro um horário livre pra você."
    )


def _slots_match_distribution(slots: List[Dict[str, datetime]]) -> bool:
    if not slots or len(slots) < 3:
        return False
    unique: List[Dict[str, datetime]] = []
    seen = set()
    for s in slots:
        key = (s["start"].isoformat(), s["end"].isoformat())
        if key in seen:
            continue
        unique.append(s)
        seen.add(key)
    slots = unique
    if len(slots) < 3:
        return False
    by_day: Dict[Any, List[Dict[str, datetime]]] = {}
    for s in slots:
        d = s["start"].date()
        by_day.setdefault(d, []).append(s)
    if len(by_day) != 2:
        return False
    counts = sorted(len(v) for v in by_day.values())
    if counts != [1, 2]:
        return False
    for day, items in by_day.items():
        if len(items) != 2:
            continue
        has_morning = any(x["start"].hour < 12 for x in items)
        has_afternoon = any(x["start"].hour >= 13 for x in items)
        return has_morning and has_afternoon
    return False


def _enforce_slot_distribution(slots: List[Dict[str, datetime]]) -> List[Dict[str, datetime]]:
    if not slots:
        return []

    unique: List[Dict[str, datetime]] = []
    seen = set()
    for s in slots:
        key = (s["start"].isoformat(), s["end"].isoformat())
        if key in seen:
            continue
        unique.append(s)
        seen.add(key)

    candidates = sorted(unique, key=lambda s: s["start"])
    by_day: Dict[Any, List[Dict[str, datetime]]] = {}
    for s in candidates:
        d = s["start"].date()
        by_day.setdefault(d, []).append(s)

    days = sorted(by_day.keys())
    if len(days) < 2:
        return candidates[:3]

    earliest_three = candidates[:3]
    if len(earliest_three) >= 3:
        spread_days = (earliest_three[-1]["start"].date() - earliest_three[0]["start"].date()).days
        if spread_days > 2:
            return earliest_three

    def _pick_single(day_slots: List[Dict[str, datetime]]) -> Dict[str, datetime]:
        day_slots = sorted(day_slots, key=lambda s: s["start"])
        late = [s for s in day_slots if s["start"].hour >= 16]
        return (late[0] if late else day_slots[0])

    def _pick_pair(day_slots: List[Dict[str, datetime]]) -> Optional[List[Dict[str, datetime]]]:
        day_slots = sorted(day_slots, key=lambda s: s["start"])
        if len(day_slots) < 2:
            return None
        morning = [s for s in day_slots if s["start"].hour < 12]
        afternoon = [s for s in day_slots if s["start"].hour >= 13]
        if morning and afternoon:
            return [morning[0], afternoon[0]]
        if len(day_slots) >= 2:
            a = day_slots[0]
            b = day_slots[-1] if day_slots[-1] is not day_slots[0] else day_slots[1]
            return [a, b]
        return None

    def _pick_pair_strict(day_slots: List[Dict[str, datetime]]) -> Optional[List[Dict[str, datetime]]]:
        day_slots = sorted(day_slots, key=lambda s: s["start"])
        morning = [s for s in day_slots if s["start"].hour < 12]
        afternoon = [s for s in day_slots if s["start"].hour >= 13]
        if morning and afternoon:
            return [morning[0], afternoon[0]]
        return None

    for i, day_single in enumerate(days[:-1]):
        single = _pick_single(by_day[day_single])
        for day_double in days[i + 1:]:
            pair = _pick_pair_strict(by_day[day_double])
            if pair:
                chosen = [single] + pair
                chosen_unique = []
                chosen_seen = set()
                for s in chosen:
                    key = (s["start"].isoformat(), s["end"].isoformat())
                    if key in chosen_seen:
                        continue
                    chosen_unique.append(s)
                    chosen_seen.add(key)
                if len(chosen_unique) < 3:
                    remaining = [s for s in candidates if (s["start"].isoformat(), s["end"].isoformat()) not in chosen_seen]
                    chosen_unique.extend(remaining[: 3 - len(chosen_unique)])
                chosen_three = chosen_unique[:3]
                if chosen_three:
                    spread_days = (chosen_three[-1]["start"].date() - chosen_three[0]["start"].date()).days
                    if spread_days > 2:
                        return earliest_three
                return chosen_three

    for i, day_single in enumerate(days[:-1]):
        single = _pick_single(by_day[day_single])
        for day_double in days[i + 1:]:
            pair = _pick_pair(by_day[day_double])
            if pair:
                chosen = [single] + pair
                chosen_unique = []
                chosen_seen = set()
                for s in chosen:
                    key = (s["start"].isoformat(), s["end"].isoformat())
                    if key in chosen_seen:
                        continue
                    chosen_unique.append(s)
                    chosen_seen.add(key)
                if len(chosen_unique) < 3:
                    remaining = [s for s in candidates if (s["start"].isoformat(), s["end"].isoformat()) not in chosen_seen]
                    chosen_unique.extend(remaining[: 3 - len(chosen_unique)])
                chosen_three = chosen_unique[:3]
                if chosen_three:
                    spread_days = (chosen_three[-1]["start"].date() - chosen_three[0]["start"].date()).days
                    if spread_days > 2:
                        return earliest_three
                return chosen_three

    for day_double in days:
        pair = _pick_pair(by_day[day_double])
        if not pair:
            continue
        for day_single in days:
            if day_single == day_double:
                continue
            single = _pick_single(by_day[day_single])
            chosen = [single] + pair
            chosen_unique = []
            chosen_seen = set()
            for s in chosen:
                key = (s["start"].isoformat(), s["end"].isoformat())
                if key in chosen_seen:
                    continue
                chosen_unique.append(s)
                chosen_seen.add(key)
            if len(chosen_unique) < 3:
                remaining = [s for s in candidates if (s["start"].isoformat(), s["end"].isoformat()) not in chosen_seen]
                chosen_unique.extend(remaining[: 3 - len(chosen_unique)])
            chosen_three = chosen_unique[:3]
            if chosen_three:
                spread_days = (chosen_three[-1]["start"].date() - chosen_three[0]["start"].date()).days
                if spread_days > 2:
                    return earliest_three
            return chosen_three

    return candidates[:3]


def _suggest_from_now(session: Dict[str, Any]) -> str:
    tzinfo = _get_tzinfo(session["timezone"])
    now = datetime.now(tzinfo)

    work_start_h, work_start_m = map(int, str(session["workStart"]).split(":"))
    work_end_h, work_end_m = map(int, str(session["workEnd"]).split(":"))
    work_start_time = time(work_start_h, work_start_m)
    work_end_time = time(work_end_h, work_end_m)
    imp = session.get("impersonateEmail")

    def _next_business_day(d):
        while d.weekday() >= 5:
            d = d + timedelta(days=1)
        return d

    def _round_up_30(dt: datetime) -> datetime:
        dt = dt.replace(second=0, microsecond=0)
        add = (30 - (dt.minute % 30)) % 30
        return dt + timedelta(minutes=add)

    def _find_slot_in_window(window_start: datetime, window_end: datetime) -> Optional[Dict[str, datetime]]:
        try:
            slot = gcal_scheduler.find_next_slot(
                calendar_id=session["calendarId"],
                start_from=window_start,
                duration_minutes=session["duration"],
                work_start=work_start_time,
                work_end=work_end_time,
                max_days_ahead=14,
                impersonate_email=imp,
            )
        except Exception:
            return None
        if not slot:
            return None
        if slot["start"] >= window_end or slot["end"] > window_end:
            return None
        # Garante que o slot nao eh no passado e respeita o min_start
        if slot["start"] < window_start:
            return None
        return slot

    def _diverse_slots_from_now() -> List[Dict[str, datetime]]:
        duration = int(session["duration"])
        # CRÍTICO: day0 deve ser hoje se ainda há tempo, senão amanhã
        min_start = now + timedelta(hours=1)
        if min_start.time() < work_end_time and (min_start + timedelta(minutes=duration)).time() <= work_end_time:
            # Ainda há tempo hoje
            day0 = now.date()
        else:
            # Não há tempo hoje, vai para amanhã
            day0 = _next_business_day(now.date() + timedelta(days=1))
        day1 = _next_business_day(day0 + timedelta(days=1))

        chosen: List[Dict[str, datetime]] = []

        # Tarde (hoje se ainda houver tempo): 13h-17h30
        late_start_t = time(13, 0)
        late_end_t = time(17, 30)
        if late_start_t < late_end_t:
            w0_start = datetime.combine(day0, late_start_t, tzinfo=tzinfo)
            # CRÍTICO: Se for hoje, garante que seja pelo menos 1 hora a partir de agora
            if now.date() == day0:
                if w0_start < min_start:
                    w0_start = min_start
                    # Arredonda para o próximo intervalo de 15 minutos (00, 15, 30, 45)
                    w0_start = w0_start.replace(second=0, microsecond=0)
                    minutes_to_add = 15 - (w0_start.minute % 15)
                    if minutes_to_add == 15:
                        minutes_to_add = 0
                    w0_start = w0_start + timedelta(minutes=minutes_to_add)
                # Garante que está dentro do período da tarde (13h-17h30)
                if w0_start.time() < late_start_t:
                    w0_start = datetime.combine(day0, late_start_t, tzinfo=tzinfo)
                elif w0_start.time() >= late_end_t or (w0_start + timedelta(minutes=duration)).time() > late_end_t:
                    # Não há tempo hoje, pula para amanhã
                    day0 = _next_business_day(day0 + timedelta(days=1))
                    w0_start = datetime.combine(day0, late_start_t, tzinfo=tzinfo)
            w0_end = datetime.combine(day0, late_end_t, tzinfo=tzinfo)
            if w0_start + timedelta(minutes=duration) <= w0_end and w0_start >= min_start:
                s0 = _find_slot_in_window(w0_start, w0_end)
                if s0 and s0["start"] >= min_start:
                    chosen.append(s0)

        # Manhã: 8h-12h
        m_start_t = time(8, 0)
        m_end_t = time(12, 0)
        if m_start_t < m_end_t:
            w1_start = datetime.combine(day1, m_start_t, tzinfo=tzinfo)
            w1_end = datetime.combine(day1, m_end_t, tzinfo=tzinfo)
            if w1_start + timedelta(minutes=duration) <= w1_end:
                s1 = _find_slot_in_window(w1_start, w1_end)
                if s1:
                    chosen.append(s1)

        # Tarde: 13h-17h30
        a_start_t = time(13, 0)
        a_end_t = time(17, 30)
        if a_start_t < a_end_t:
            w2_start = datetime.combine(day1, a_start_t, tzinfo=tzinfo)
            w2_end = datetime.combine(day1, a_end_t, tzinfo=tzinfo)
            if w2_start + timedelta(minutes=duration) <= w2_end:
                s2 = _find_slot_in_window(w2_start, w2_end)
                if s2:
                    chosen.append(s2)

        if len(chosen) < 3:
            # Tarde adicional (se ainda precisar de mais slots): 13h-17h30
            l2_start_t = time(13, 0)
            l2_end_t = time(17, 30)
            if l2_start_t < l2_end_t:
                w3_start = datetime.combine(day1, l2_start_t, tzinfo=tzinfo)
                w3_end = datetime.combine(day1, l2_end_t, tzinfo=tzinfo)
                if w3_start + timedelta(minutes=duration) <= w3_end:
                    s3 = _find_slot_in_window(w3_start, w3_end)
                    if s3:
                        chosen.append(s3)

        unique = []
        seen = set()
        for s in chosen:
            key = (s["start"].isoformat(), s["end"].isoformat())
            if key not in seen:
                unique.append(s)
                seen.add(key)
        return unique

    # Calcula o horário de início da busca
    # CRÍTICO: Sempre começa a partir de AGORA (ou pelo menos 1 hora a partir de agora)
    # Se ainda há tempo hoje (pelo menos 1 hora antes do fim do expediente), tenta hoje
    # Caso contrário, começa amanhã cedo
    min_start = now + timedelta(hours=1)  # Mínimo 1 hora a partir de agora
    
    if min_start.time() < work_end_time and (min_start + timedelta(minutes=session["duration"])).time() <= work_end_time:
        # Ainda há tempo hoje - arredonda para o próximo intervalo de 15 minutos
        min_start_clean = min_start.replace(second=0, microsecond=0)
        minutes_to_add = 15 - (min_start_clean.minute % 15)
        if minutes_to_add == 15:
            minutes_to_add = 0
        start_from = min_start_clean + timedelta(minutes=minutes_to_add)
        # Se passar do expediente, vai para amanhã
        if start_from.time() >= work_end_time or (start_from + timedelta(minutes=session["duration"])).time() > work_end_time:
            next_day = now.date() + timedelta(days=1)
            # Pula finais de semana
            while next_day.weekday() >= 5:
                next_day += timedelta(days=1)
            start_from = datetime.combine(next_day, work_start_time, tzinfo=tzinfo)
    else:
        # Já passou do expediente ou não há tempo suficiente hoje, começa amanhã
        next_day = now.date() + timedelta(days=1)
        # Pula finais de semana
        while next_day.weekday() >= 5:
            next_day += timedelta(days=1)
        start_from = datetime.combine(next_day, work_start_time, tzinfo=tzinfo)
    
    print(f"[SCHEDULING] [DEBUG] _suggest_from_now: start_from = {start_from} (agora = {now})")

    try:
        if imp:
            # os.environ["GOOGLE_IMPERSONATE_EMAIL"] = imp
            pass

        slots = _diverse_slots_from_now()
        if len(slots) < 3 or not _slots_match_distribution(slots):
            extra = gcal_scheduler.find_next_slots(
                calendar_id=session["calendarId"],
                start_from=start_from,
                count=12,
                duration_minutes=session["duration"],
                work_start=work_start_time,
                work_end=work_end_time,
                impersonate_email=imp,
            )
            seen = {(s["start"].isoformat(), s["end"].isoformat()) for s in slots}
            for s in extra:
                key = (s["start"].isoformat(), s["end"].isoformat())
                if key not in seen:
                    slots.append(s)
                    seen.add(key)
                if len(slots) >= 12:
                    break
        selected = _enforce_slot_distribution(slots)
        if not _slots_match_distribution(selected) and slots:
            base_day = min(s["start"].date() for s in slots)
            next_day = _next_business_day(base_day + timedelta(days=1))
            start_from_2 = datetime.combine(next_day, work_start_time, tzinfo=tzinfo)
            extra2 = gcal_scheduler.find_next_slots(
                calendar_id=session["calendarId"],
                start_from=start_from_2,
                count=12,
                duration_minutes=session["duration"],
                work_start=work_start_time,
                work_end=work_end_time,
                impersonate_email=imp,
            )
            seen = {(s["start"].isoformat(), s["end"].isoformat()) for s in slots}
            for s in extra2:
                key = (s["start"].isoformat(), s["end"].isoformat())
                if key not in seen:
                    slots.append(s)
                    seen.add(key)
                if len(slots) >= 24:
                    break
            selected = _enforce_slot_distribution(slots)
        slots = selected
    except Exception as e:
        print(f"[SCHEDULING] Erro ao buscar slots: {e}")
        return "Sem problema. Me diz um dia e horário que te fique bom e eu organizo com nosso vendedor."
        
    if not slots:
        return "Não achei horários livres nas próximas semanas. Que dia fica melhor pra você?"

    # CRÍTICO: Filtra slots para garantir que todos sejam no futuro (pelo menos 1 hora a partir de agora)
    tzinfo = _get_tzinfo(session.get("timezone", DEFAULT_CFG.get("timezone", "America/Sao_Paulo")))
    now = datetime.now(tzinfo)
    min_start = now + timedelta(hours=1)
    
    filtered_slots = []
    for s in slots:
        slot_start = s["start"]
        # Garante que o slot seja no futuro e não seja fim de semana
        if slot_start >= min_start and slot_start.weekday() < 5:
            filtered_slots.append(s)
    
    if not filtered_slots:
        # Se não há slots futuros, busca novamente a partir de agora
        print(f"[SCHEDULING] [AVISO] Nenhum slot futuro encontrado, buscando novamente...")
        try:
            extra_slots = gcal_scheduler.find_next_slots(
                calendar_id=session["calendarId"],
                start_from=min_start,
                count=6,
                duration_minutes=session["duration"],
                work_start=work_start_time,
                work_end=work_end_time,
                impersonate_email=imp,
            )
            for s in extra_slots:
                if s["start"] >= min_start and s["start"].weekday() < 5:
                    filtered_slots.append(s)
                    if len(filtered_slots) >= 3:
                        break
        except Exception as e:
            print(f"[SCHEDULING] [ERRO] Erro ao buscar slots extras: {e}")
    
    if not filtered_slots:
        return "Não achei horários livres nas próximas semanas. Que dia fica melhor pra você?"
    
    # Pega apenas os 3 primeiros slots futuros
    slots = filtered_slots[:3]
    session["proposed_slots"] = slots
    
    print(f"[SCHEDULING] [DEBUG] Slots finais selecionados:")
    for i, s in enumerate(slots):
        print(f"  {i+1}. {s['start']} (weekday: {s['start'].weekday()}, >= min_start: {s['start'] >= min_start})")
    
    # Obtém nome do vendedor da sessão ou busca pelo contact_id
    seller_name = session.get("seller_name") or "nosso consultor"
    if seller_name == "nosso consultor":
        # Tenta obter do seller_by_contact usando o email da sessão
        try:
            impersonate_email = session.get("impersonateEmail")
            if impersonate_email:
                for cid, seller_info in seller_by_contact.items():
                    if seller_info.get("email") == impersonate_email:
                        seller_name = seller_info.get("name", "nosso consultor")
                        break
        except:
            pass
    
    msg_parts = [f"Tenho estes horários livres com o {seller_name}:"]
    for i, s in enumerate(slots):
        # Formata: 1. Segunda-feira (15/12) às 14:00
        # Mapeia weekday para nome em pt-br
        d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
        day_str = s["start"].strftime("%d/%m")
        time_str = s["start"].strftime("%H:%M")
        msg_parts.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
    
    msg_parts.append("\nQual funciona pra você?")
    return "\n".join(msg_parts)


def _extract_meeting_link(created_event: Optional[Dict[str, Any]]) -> str:
    event = created_event or {}
    conference = event.get("conferenceData") or {}
    entry_points = conference.get("entryPoints") or []
    for entry in entry_points:
        if entry.get("entryPointType") == "video" and entry.get("uri"):
            return str(entry.get("uri")).strip()
    hangout_link = str(event.get("hangoutLink") or "").strip()
    if hangout_link:
        return hangout_link
    return ""


def _is_schedule_confirmation_text(text: Optional[str]) -> bool:
    low = str(text or "").lower()
    return "agendei sua reunião" in low or "reagendei sua reunião" in low


def _has_forbidden_meeting_link(text: Optional[str]) -> bool:
    low = str(text or "").lower()
    return "meet.google.com/" in low or "google.com/calendar/event" in low


def _looks_like_slot_selection_text(text: Optional[str]) -> bool:
    low = str(text or "").strip().lower()
    if not low:
        return False
    if low in ["1", "2", "3", "um", "dois", "três", "tres"]:
        return True
    if any(word in low for word in ["primeiro", "segundo", "terceiro", "opção 1", "opção 2", "opção 3", "opcao 1", "opcao 2", "opcao 3"]):
        return True
    patterns = [
        r"\bsegunda\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\bter[çc]a\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\bquarta\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\bquinta\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\bsexta\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\bamanh[ãa]\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\b\d{1,2}/\d{1,2}\b.*\b\d{1,2}[:h]\d{0,2}\b",
        r"\bàs?\s*\d{1,2}[:h]\d{0,2}\b",
    ]
    return any(re.search(pattern, low) for pattern in patterns)


def process_scheduling_completion(contact_id: str, session: dict, start_dt: datetime, end_dt: datetime) -> str:
    print("="*80)
    print("[SCHEDULING] [INICIO] ========== process_scheduling_completion CHAMADO ==========")
    print(f"[SCHEDULING] [INICIO] Contact ID: {contact_id}")
    print(f"[SCHEDULING] [INICIO] Start: {start_dt}, End: {end_dt}")
    print("="*80)
    try:
        imp = session.get("impersonateEmail")
        if imp:
            # os.environ["GOOGLE_IMPERSONATE_EMAIL"] = imp
            pass
        sector = session.get("sector")
        cal_id = session.get("calendarId") or "primary"
        lead_info = lead_data_by_contact.get(contact_id) or {"sector": sector, "data": {}}
        data = lead_info.get("data") or {}
        summary_txt = _summarize_data({"Setor": sector, **(data or {})})
        ddd = _extract_ddd(contact_id)
        seller = dict(_route_seller(ddd, data.get("state") or data.get("estado") or data.get("uf"), sector) or {})
        sector_low = (sector or "").lower()
        safe_print(f"[SCHEDULING] [INICIO] Sector: {sector}, Seller: {seller.get('name', 'N/A')}")
        
        # CRÍTICO: Garante que os datetimes têm timezone
        tz_name = session.get("timezone", DEFAULT_CFG.get("timezone", "America/Sao_Paulo"))
        tzinfo = _get_tzinfo(tz_name)
        if start_dt.tzinfo is None:
            print(f"[SCHEDULING] [AVISO] start_dt sem timezone, adicionando {tz_name}")
            start_dt = start_dt.replace(tzinfo=tzinfo)
        if end_dt.tzinfo is None:
            print(f"[SCHEDULING] [AVISO] end_dt sem timezone, adicionando {tz_name}")
            end_dt = end_dt.replace(tzinfo=tzinfo)
        
        safe_print(f"[SCHEDULING] [INICIO] process_scheduling_completion chamado")
        safe_print(f"[SCHEDULING] [INICIO]   - Contact ID: {contact_id}")
        safe_print(f"[SCHEDULING] [INICIO]   - Start: {start_dt} (tzinfo: {start_dt.tzinfo})")
        safe_print(f"[SCHEDULING] [INICIO]   - End: {end_dt} (tzinfo: {end_dt.tzinfo})")
        safe_print(f"[SCHEDULING] [INICIO]   - Sector: {sector} (lower: {sector_low})")
        safe_print(f"[SCHEDULING] [INICIO]   - Calendar ID: {cal_id}")
        safe_print(f"[SCHEDULING] [INICIO]   - Seller: {seller.get('name', 'N/A')}")
        safe_print(f"[SCHEDULING] [INICIO]   - Data keys: {list(data.keys())}")
        safe_print(f"[SCHEDULING] [INICIO]   - salesforce_leads_by_contact.get({contact_id}): {salesforce_leads_by_contact.get(contact_id)}")
        safe_print(f"[SCHEDULING] [INICIO]   - pipedrive_deals_by_contact.get({contact_id}): {pipedrive_deals_by_contact.get(contact_id)}")
        # Para setor "cidades": cria no Pipedrive
        if sector_low == "cidades":
            safe_print(f"[SCHEDULING] [DEBUG] Setor e 'cidades' - vai criar no Pipedrive")
            safe_print(f"[SCHEDULING] [DEBUG] Verificando se deal ja existe: {contact_id in pipedrive_deals_by_contact}")
            if contact_id not in pipedrive_deals_by_contact:
                try:
                    print(f"[SCHEDULING] [PIPEDRIVE] Criando deal no Pipedrive...")
                    pd_owner = seller.get("pipedrive_user_id")
                    print(f"[SCHEDULING] [PIPEDRIVE]   - Owner ID: {pd_owner}")
                    print(f"[SCHEDULING] [PIPEDRIVE]   - Contact: {data.get('Contato') or data.get('nome')}")
                    print(f"[SCHEDULING] [PIPEDRIVE]   - Email: {data.get('email')}")
                    print(f"[SCHEDULING] [PIPEDRIVE]   - Company: {data.get('empresa')}")
                    deal_id = crm.create_person_and_deal_pipedrive({
                        "contact_name": data.get("Contato") or data.get("nome"),
                        "email": data.get("email"),
                        "phone": data.get("phone"),
                        "sector": sector,
                        "company": data.get("empresa"),
                        "source": "WhatsApp",
                        "summary": summary_txt,
                    }, owner_id=pd_owner)
                    if deal_id:
                        pipedrive_url = os.getenv('PIPEDRIVE_BASE_URL', 'https://example.pipedrive.com').rstrip('/')
                        pipedrive_link = f"{pipedrive_url}/deal/{deal_id}"
                        pipedrive_deals_by_contact[contact_id] = {
                            "id": deal_id,
                            "link": pipedrive_link
                        }
                        print(f"[SCHEDULING] [PIPEDRIVE] [OK] Deal criado: {deal_id}")
                        print(f"[SCHEDULING] [PIPEDRIVE] [OK] Link salvo: {pipedrive_link}")
                        print(f"[SCHEDULING] [PIPEDRIVE] [OK] pipedrive_deals_by_contact[{contact_id}]: {pipedrive_deals_by_contact.get(contact_id)}")
                        # CRÍTICO: Salva o estado imediatamente após criar o deal
                        try:
                            from conversation_persistence import save_conversation_state
                            save_conversation_state(
                                conversation_history,
                                lead_data_by_contact,
                                scheduling_sessions,
                                seller_by_contact,
                                salesforce_leads_by_contact,
                                pipedrive_deals_by_contact,
                                calendar_events_by_contact
                            )
                            safe_print(f"[SCHEDULING] [PIPEDRIVE] [OK] Estado salvo na persistencia")
                        except Exception as save_error:
                            safe_print(f"[SCHEDULING] [PIPEDRIVE] [ERRO] Erro ao salvar estado: {save_error}")
                            import traceback
                            safe_print(f"[SCHEDULING] [PIPEDRIVE] [ERRO] Traceback: {traceback.format_exc()}")
                    else:
                        print(f"[SCHEDULING] [PIPEDRIVE] [ERRO] Deal não foi criado (retornou None)")
                except Exception as e:
                    print(f"[SCHEDULING] [PIPEDRIVE] [ERRO] Erro ao criar deal: {e}")
                    import traceback
                    traceback.print_exc()
            # Para "cidades", NÃO cria no Salesforce - apenas Pipedrive
        else:
            safe_print(f"[SCHEDULING] [DEBUG] Setor nao e 'cidades' (e '{sector_low}') - vai criar no Salesforce")
            safe_print(f"[SCHEDULING] [DEBUG] Verificando se lead ja existe: {salesforce_leads_by_contact.get(contact_id)}")
            lead_exists = salesforce_leads_by_contact.get(contact_id) is not None
            print(f"[SCHEDULING] [SALESFORCE] lead_exists = {lead_exists}")
            if not lead_exists:
                print("[SCHEDULING] [SALESFORCE] ========== CRIANDO LEAD NO SALESFORCE ==========")
                print(f"[SCHEDULING] [SALESFORCE] Lead nao existe - criando agora")
                print(f"[SCHEDULING] [SALESFORCE] Seller info: {seller}")
                print(f"[SCHEDULING] [SALESFORCE] Seller salesforce_user_id: {seller.get('salesforce_user_id')}")
                try:
                    print(f"[SCHEDULING] [SALESFORCE] Criando lead no Salesforce...")
                    print(f"[SCHEDULING] [SALESFORCE]   - Owner ID: {seller.get('salesforce_user_id')}")
                    print(f"[SCHEDULING] [SALESFORCE]   - Setor: {sector}")
                    print(f"[SCHEDULING] [SALESFORCE]   - Contact ID: {contact_id}")
                    print(f"[SCHEDULING] [SALESFORCE]   - Data keys: {list(data.keys())}")
                    lead_data = _prepare_salesforce_data(data, sector)
                    print(f"[SCHEDULING] [SALESFORCE]   - Lead data keys: {list(lead_data.keys())}")
                    print(f"[SCHEDULING] [SALESFORCE]   - Lead data sample: {str(lead_data)[:200]}")
                    print(f"[SCHEDULING] [SALESFORCE] Chamando create_lead_salesforce...")
                    print(f"[SCHEDULING] [SALESFORCE]   - owner_id: {seller.get('salesforce_user_id')}")
                    print(f"[SCHEDULING] [SALESFORCE]   - sector: {sector}")
                    print(f"[SCHEDULING] [SALESFORCE]   - summary length: {len(summary_txt) if summary_txt else 0}")
                    try:
                        lid = crm.create_lead_salesforce(lead_data, owner_id=seller.get("salesforce_user_id"), sector=sector, summary=summary_txt)
                        print(f"[SCHEDULING] [SALESFORCE] create_lead_salesforce retornou: {lid} (type: {type(lid)})")
                    except Exception as create_error:
                        print(f"[SCHEDULING] [SALESFORCE] [ERRO] Exceção ao criar lead: {create_error}")
                        import traceback
                        print(f"[SCHEDULING] [SALESFORCE] [ERRO] Traceback completo:")
                        traceback.print_exc()
                        lid = None
                    
                    if lid:
                        print(f"[SCHEDULING] [SALESFORCE] [OK][OK][OK] Lead ID recebido: {lid} [OK][OK][OK]")
                        sf_link_created = _build_sf_lead_link(lid)
                        print(f"[SCHEDULING] [SALESFORCE] [OK] Link gerado: {sf_link_created}")
                        salesforce_leads_by_contact[contact_id] = {"id": lid, "link": sf_link_created}
                        print(f"[SCHEDULING] [SALESFORCE] [OK] Lead salvo em salesforce_leads_by_contact[{contact_id}]")
                        print(f"[SCHEDULING] [SALESFORCE] [OK] Verificando se foi salvo: {salesforce_leads_by_contact.get(contact_id)}")
                        print(f"[SCHEDULING] [SALESFORCE] [OK] Estado ANTES de salvar: salesforce_leads_by_contact tem {len(salesforce_leads_by_contact)} leads")
                        # CRÍTICO: Salva o estado imediatamente após criar o lead
                        print(f"[SCHEDULING] [SALESFORCE] [PERSISTENCE] Salvando estado na persistencia...")
                        try:
                            from conversation_persistence import save_conversation_state
                            save_result = save_conversation_state(
                                conversation_history,
                                lead_data_by_contact,
                                scheduling_sessions,
                                seller_by_contact,
                                salesforce_leads_by_contact,
                                pipedrive_deals_by_contact,
                                calendar_events_by_contact
                            )
                            print(f"[SCHEDULING] [SALESFORCE] [PERSISTENCE] save_conversation_state retornou: {save_result}")
                            print(f"[SCHEDULING] [SALESFORCE] [OK] Estado salvo na persistencia")
                            print(f"[SCHEDULING] [SALESFORCE] [OK] Estado DEPOIS de salvar: salesforce_leads_by_contact tem {len(salesforce_leads_by_contact)} leads")
                        except Exception as save_error:
                            print(f"[SCHEDULING] [SALESFORCE] [ERRO] Erro ao salvar estado: {save_error}")
                            import traceback
                            print(f"[SCHEDULING] [SALESFORCE] [ERRO] Traceback completo:")
                            traceback.print_exc()
                    else:
                        safe_print(f"[SCHEDULING] [SALESFORCE] [ERRO] Lead nao foi criado (retornou None)")
                        safe_print(f"[SCHEDULING] [SALESFORCE] [ERRO] Verifique os logs do CRM para mais detalhes")
                        import traceback
                        safe_print(f"[SCHEDULING] [SALESFORCE] [ERRO] Traceback do create_lead_salesforce:")
                        # Não podemos fazer traceback aqui, mas podemos logar o que temos
                        safe_print(f"[SCHEDULING] [SALESFORCE] [ERRO] Dados enviados: owner_id={seller.get('salesforce_user_id')}, sector={sector}")
                except Exception as e:
                    safe_print(f"[SCHEDULING] [SALESFORCE] [ERRO] Erro ao criar lead: {e}")
                    import traceback
                    error_trace = traceback.format_exc()
                    safe_print(f"[SCHEDULING] [SALESFORCE] [ERRO] Traceback completo:")
                    safe_print(error_trace)
            else:
                safe_print(f"[SCHEDULING] [SALESFORCE] [INFO] Lead ja existe: {salesforce_leads_by_contact.get(contact_id)}")
        # Links do CRM: Pipedrive para cidades, Salesforce para outros
        sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
        pipedrive_link = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
        crm_link_text = ""
        if sector_low == "cidades" and pipedrive_link:
            crm_link_text = f"CRM (Pipedrive): {pipedrive_link}"
        elif sf_link:
            crm_link_text = f"CRM (Salesforce): {sf_link}"
        
        # Monta descrição apenas com mensagem de parabéns e link do CRM (sem dados do cliente)
        desc_parts = [
            "Parabens pela iniciativa de buscar solucoes sustentaveis que trazem impacto verdadeiro ao nosso mundo!",
            "Obrigado por escolher a Silicon para te auxiliar no seu objetivo, nosso time ira te dar todo suporte necessario a partir de agora"
        ]
        if crm_link_text:
            desc_parts.append("")
            # desc_parts.append(crm_link_text) # REMOVIDO: Link do CRM nao vai para o evento do Google Calendar
        desc = "\n".join(desc_parts)
        attendees = [data.get("email")] if data.get("email") else []
        event_location = None
        if data.get("localizacao"):
            event_location = data.get("localizacao")
        elif data.get("city"):
            event_location = data.get("city")

        print(f"[SCHEDULING] [CALENDAR] Criando evento no Google Calendar...")
        print(f"[SCHEDULING] [CALENDAR]   - Calendar ID: {cal_id}")
        print(f"[SCHEDULING] [CALENDAR]   - Impersonate Email: {imp or 'N/A'}")
        print(f"[SCHEDULING] [CALENDAR]   - Start: {start_dt}")
        print(f"[SCHEDULING] [CALENDAR]   - End: {end_dt}")
        print(f"[SCHEDULING] [CALENDAR]   - Attendees: {attendees}")
        print(f"[SCHEDULING] [CALENDAR]   - Location: {event_location or 'N/A'}")
        
        # Verifica se é reagendamento (se já existe um evento para este contato)
        old_event_id = calendar_events_by_contact.get(contact_id)
        if old_event_id:
            try:
                print(f"[SCHEDULING] [REAGENDAR] Removendo evento antigo: {old_event_id}")
                gcal_scheduler.delete_event(cal_id, old_event_id, imp)
                
                # Notifica consultor sobre o cancelamento do horário antigo
                slack_id = seller.get("slack_user_id")
                if slack_id:
                    nome_cliente = data.get('Contato') or data.get('nome') or "Cliente"
                    empresa_cliente = data.get('empresa') or "Empresa não informada"
                    # Mensagem curta avisando que o horário antigo foi removido
                    delete_msg = f"🔄 *Reagendamento em andamento*\n\nO cliente {nome_cliente} ({empresa_cliente}) solicitou um novo horário. A reunião anterior ({old_event_id}) foi removida."
                    slack_notify.notify_user(slack_id, delete_msg)
            except Exception as e:
                print(f"[SCHEDULING] [REAGENDAR] [AVISO] Erro ao remover evento antigo ou notificar: {e}")

        created = None
        try:
            created = gcal_scheduler.create_event(
                calendar_id=cal_id,
                summary="Reunião com vendedor",
                description=desc,
                start_dt=start_dt,
                end_dt=end_dt,
                attendees=attendees,
                location=event_location,
                impersonate_email=imp,
            )
            if created and created.get('id'):
                event_id = created.get('id')
                # Armazena event_id para permitir reagendamento futuro
                calendar_events_by_contact[contact_id] = event_id
                
                # Persistência: Salva o estado imediatamente após atualizar calendar_events_by_contact
                try:
                    from conversation_persistence import save_conversation_state
                    save_conversation_state(
                        conversation_history,
                        lead_data_by_contact,
                        scheduling_sessions,
                        seller_by_contact,
                        salesforce_leads_by_contact,
                        pipedrive_deals_by_contact,
                        calendar_events_by_contact
                    )
                    print(f"[SCHEDULING] [CALENDAR] [PERSISTENCE] Estado salvo com novo event_id")
                except Exception as save_error:
                    print(f"[SCHEDULING] [CALENDAR] [AVISO] Erro ao salvar estado após criar evento: {save_error}")

                safe_print(f"[SCHEDULING] [CALENDAR] [OK] Evento criado com sucesso!")
                safe_print(f"[SCHEDULING] [CALENDAR]   - Event ID: {event_id}")
                safe_print(f"[SCHEDULING] [CALENDAR]   - Link: {created.get('htmlLink', 'N/A')}")
                print(f"[SCHEDULING] [CALENDAR] [OK] Event ID armazenado para reagendamento: {event_id}")
                # Adiciona link do Meet na descrição se disponível
                meet_link = None
                if created.get('conferenceData') and created['conferenceData'].get('entryPoints'):
                    for entry in created['conferenceData']['entryPoints']:
                        if entry.get('entryPointType') == 'video':
                            meet_link = entry.get('uri')
                            break
                if meet_link:
                    print(f"[SCHEDULING] [CALENDAR]   - Meet Link: {meet_link}")
                    # Atualiza descrição com link do Meet (sem dados do cliente)
                    desc_with_meet_parts = [
                        "Parabens pela iniciativa de buscar solucoes sustentaveis que trazem impacto verdadeiro ao nosso mundo!",
                        "Obrigado por escolher a Silicon para te auxiliar no seu objetivo, nosso time ira te dar todo suporte necessario a partir de agora"
                    ]
                    desc_with_meet_parts.append("")
                    desc_with_meet_parts.append(f"Link da reunião (Google Meet): {meet_link}")
                    if crm_link_text:
                        desc_with_meet_parts.append("")
                        # desc_with_meet_parts.append(crm_link_text) # REMOVIDO: Link do CRM nao vai para o evento
                    desc_with_meet = "\n".join(desc_with_meet_parts)
                    # Atualiza evento com descrição incluindo link do Meet
                    try:
                        event_update = {
                            "description": desc_with_meet
                        }
                        svc = gcal_scheduler.get_calendar_service(imp)
                        svc.events().patch(calendarId=cal_id, eventId=created.get('id'), body=event_update).execute()
                        desc = desc_with_meet
                        safe_print(f"[SCHEDULING] [CALENDAR] [OK] Descricao atualizada com link do Meet")
                    except Exception as e:
                        print(f"[SCHEDULING] [CALENDAR] [AVISO] Erro ao atualizar descrição com link do Meet: {e}")
            else:
                print(f"[SCHEDULING] [CALENDAR] [ERRO] create_event retornou None ou sem ID!")
                print(f"[SCHEDULING] [CALENDAR]   - Resposta completa: {created}")
        except Exception as e:
            print(f"[SCHEDULING] [CALENDAR] [ERRO] Erro ao criar evento: {e}")
            import traceback
            traceback.print_exc()
            # Não re-raise aqui, vamos continuar e tentar notificar o vendedor
            created = None
        if not created:
            # Se não conseguiu criar o evento, retorna mensagem de erro
            with global_lock:
                scheduling_sessions.pop(contact_id, None)
            return "Desculpe, ocorreu um erro ao criar o evento na agenda. Nosso consultor será notificado e entrará em contato para agendar manualmente."
        link = _extract_meeting_link(created)
        when_txt = start_dt.strftime('%d/%m/%Y às %H:%M')
        try:
            slack_id = seller.get("slack_user_id")
            if slack_id:
                title = created.get("summary") or "Reunião"
                # Links do CRM: Pipedrive para cidades, Salesforce para outros
                sf_link_slack = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
                pipedrive_link_slack = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
                
                print(f"[SCHEDULING] [SLACK] [DEBUG] Buscando links do CRM...")
                print(f"[SCHEDULING] [SLACK] [DEBUG]   - Sector: {sector_low}")
                print(f"[SCHEDULING] [SLACK] [DEBUG]   - Salesforce link: {sf_link_slack}")
                print(f"[SCHEDULING] [SLACK] [DEBUG]   - Pipedrive link: {pipedrive_link_slack}")
                print(f"[SCHEDULING] [SLACK] [DEBUG]   - salesforce_leads_by_contact[{contact_id}]: {salesforce_leads_by_contact.get(contact_id)}")
                print(f"[SCHEDULING] [SLACK] [DEBUG]   - pipedrive_deals_by_contact[{contact_id}]: {pipedrive_deals_by_contact.get(contact_id)}")
                
                crm_link_slack = ""
                if sector_low == "cidades" and pipedrive_link_slack:
                    crm_link_slack = f"Pipedrive: {pipedrive_link_slack}"
                elif sf_link_slack:
                    crm_link_slack = f"Salesforce: {sf_link_slack}"
                
                print(f"[SCHEDULING] [SLACK] [DEBUG]   - CRM link final: {crm_link_slack}")
                
                msg_parts_slack = [
                    f"Reunião agendada: {when_txt} – {title}."
                ]
                agenda_link = created.get("htmlLink", "") or link
                if agenda_link:
                    msg_parts_slack.append(f"Agenda: {agenda_link}")
                msg_parts_slack.append("")
                msg_parts_slack.append(f"Resumo:\n{summary_txt}")
                # Sempre inclui o link do CRM se disponível
                if crm_link_slack:
                    msg_parts_slack.append("")
                    msg_parts_slack.append(f"CRM: {crm_link_slack}")
                else:
                    print(f"[SCHEDULING] [SLACK] [AVISO] Link do CRM não disponível para incluir na mensagem!")
                msg = "\n".join(msg_parts_slack)
                try:
                    print(f"[SCHEDULING] [SLACK] Enviando notificação para {slack_id}...")
                    result = slack_notify.notify_user(slack_id, msg)
                    if not result:
                        # Se falhou e o ID começa com 'D' (DM channel), tenta usar o email
                        if slack_id.startswith('D'):
                            email = seller.get("email")
                            if email:
                                print(f"[SCHEDULING] [SLACK] [FALLBACK] Tentando usar email como fallback: {email}")
                                slack_notify.notify_user(email, msg)
                except Exception as e:
                    print(f"[SCHEDULING] [SLACK] [ERRO] Exceção ao enviar notificação: {e}")
                    import traceback
                    traceback.print_exc()
        except Exception as e:
            print(f"[SCHEDULING] [SLACK] [ERRO] Exceção geral ao processar notificação: {e}")
            import traceback
            with global_lock:
                scheduling_sessions.pop(contact_id, None)
        # Mensagem educada com link, agradecimento e oferta de ajuda
        print(f"[SCHEDULING] [FIM] ========== process_scheduling_completion FINALIZADO ==========")
        print(f"[SCHEDULING] [FIM] Evento criado: {event_id if 'event_id' in locals() else 'N/A'}")
        print(f"[SCHEDULING] [FIM] Lead criado: {lid if 'lid' in locals() else 'N/A'}")
        print(f"[SCHEDULING] [FIM] salesforce_leads_by_contact[{contact_id}]: {salesforce_leads_by_contact.get(contact_id)}")
        print("="*80)
        
        with global_lock:
            scheduling_sessions[contact_id] = {
                "stage": "await_extra_guest",
                "event_id": event_id if 'event_id' in locals() else "",
                "calendarId": cal_id,
                "impersonateEmail": imp,
                "seller_name": seller.get("name", "nosso consultor"),
            }
            
        mensagem = f"Perfeito! Agendei sua reunião para {when_txt}.\n\n"
        if link:
            mensagem += f"Link da reunião: {link}\n\n"
        else:
            raise RuntimeError("Evento criado sem link válido do Google Meet")
        mensagem += "Obrigada pelo contato! Você receberá um convite por email.\n\n"
        mensagem += "Se quiser, posso adicionar mais alguém na reunião. É só me mandar o e-mail."
        return mensagem
    except Exception:
        try:
            ddd = _extract_ddd(contact_id)
            seller = dict(_route_seller(ddd, None, session.get("sector")) or {})
            slack_id = seller.get("slack_user_id")
            if slack_id:
                when_txt = start_dt.strftime('%d/%m/%Y às %H:%M')
                msg = f"Lead quer reunião em {when_txt}. Confirmar manualmente."
                try:
                    slack_notify.notify_user(slack_id, msg)
                except Exception:
                    pass
        except Exception:
            pass
        scheduling_sessions.pop(contact_id, None)
        return "Perfeito! Vou confirmar com nosso vendedor e te envio a confirmação em seguida."


def _handle_scheduling(contact_id: str, user_text: str) -> str:
    session = scheduling_sessions.get(contact_id)
    if not session:
        # Sector can be inferred later; start with default
        return _start_scheduling(contact_id)

    stage = session.get("stage")
    tz_name = session.get("timezone", DEFAULT_CFG.get("timezone", "America/Sao_Paulo"))
    cal_id = session["calendarId"]

    def _extract_email_from_text(text: str) -> Optional[str]:
        import re

        m = re.search(r"\b[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}\b", text or "")
        return m.group(0) if m else None

    def _is_affirmative(text: str) -> bool:
        low = (text or "").strip().lower()
        return low in {"sim", "s", "ok", "claro", "pode", "pode sim", "quero", "yes"} or "sim" in low

    def _is_negative(text: str) -> bool:
        low = (text or "").strip().lower()
        return low in {"não", "nao", "n", "não quero", "nao quero", "não precisa", "nao precisa"} or "não" in low or "nao" in low

    def _ensure_email_in_lead(email_value: str) -> None:
        current = lead_data_by_contact.get(contact_id) or {}
        if isinstance(current, dict) and "data" in current:
            record = current
            data_dict = record.get("data") or {}
            if not isinstance(data_dict, dict):
                data_dict = {}
                record["data"] = data_dict
        else:
            data_dict = current if isinstance(current, dict) else {}
            record = {"sector": session.get("sector"), "data": data_dict}
        data_dict["email"] = email_value
        record["data"] = data_dict
        lead_data_by_contact[contact_id] = record

    if stage == "await_extra_guest":
        print("[SCHEDULING] [AWAIT_EXTRA_GUEST] ========== PROCESSANDO CONVIDADO EXTRA ==========")
        extra_email = _extract_email_from_text(user_text)
        if extra_email:
            event_id = session.get("event_id")
            calendar_id = session.get("calendarId") or "primary"
            imp = session.get("impersonateEmail")
            try:
                gcal_scheduler.add_attendee_to_event(calendar_id, event_id, extra_email, imp)
                with global_lock:
                    scheduling_sessions.pop(contact_id, None)
                return f"Perfeito! Adicionei {extra_email} como convidado na reunião. Ele também receberá o convite por email."
            except Exception as e:
                print(f"[SCHEDULING] [AWAIT_EXTRA_GUEST] [ERRO] Falha ao adicionar convidado: {e}")
                return "Não consegui adicionar esse email agora. Pode me mandar novamente para eu tentar de novo?"
        if _is_affirmative(user_text):
            return "Perfeito. Me diga o e-mail da pessoa que você quer adicionar à reunião."
        if _is_negative(user_text):
            with global_lock:
                scheduling_sessions.pop(contact_id, None)
            return "Perfeito. Seguimos com os convidados atuais da reunião."
        return "Se quiser incluir mais alguém, me envie o e-mail dessa pessoa. Se não quiser, pode me responder 'não'."

    if stage == "await_email":
        print("[SCHEDULING] [AWAIT_EMAIL] ========== PROCESSANDO EMAIL ==========")
        print(f"[SCHEDULING] [AWAIT_EMAIL] Stage detectado: await_email")
        print(f"[SCHEDULING] [AWAIT_EMAIL] User text: {user_text[:100]}...")
        email_value = _extract_email_from_text(user_text)
        print(f"[SCHEDULING] [AWAIT_EMAIL] email_value extraido: {email_value}")
        if not email_value:
            print(f"[SCHEDULING] [AWAIT_EMAIL] Email nao encontrado no texto")
            return "Para eu enviar o convite, me diga seu e-mail."
        print(f"[SCHEDULING] [AWAIT_EMAIL] Email encontrado: {email_value}")
        _ensure_email_in_lead(email_value)
        pending = session.get("pending_slot")
        print(f"[SCHEDULING] [AWAIT_EMAIL] pending_slot = {pending}")
        if not pending:
            print(f"[SCHEDULING] [AWAIT_EMAIL] Nao tem pending_slot, voltando para await_confirm")
            session["stage"] = "await_confirm"
            return _suggest_from_now(session)
        print(f"[SCHEDULING] [AWAIT_EMAIL] Tem pending_slot, chamando _complete_schedule")
        print(f"[SCHEDULING] [AWAIT_EMAIL] pending_slot = {pending}")
        start_dt = pending["start"]
        end_dt = pending["end"]
        print(f"[SCHEDULING] [AWAIT_EMAIL] start_dt = {start_dt}, end_dt = {end_dt}")
        with global_lock:
            session.pop("pending_slot", None)
        print(f"[SCHEDULING] [AWAIT_EMAIL] Chamando process_scheduling_completion agora...")
        result = process_scheduling_completion(contact_id, session, start_dt, end_dt)
        print(f"[SCHEDULING] [AWAIT_EMAIL] process_scheduling_completion retornou: {result[:100] if result else 'None'}...")
        print("[SCHEDULING] [AWAIT_EMAIL] ========================================")
        return result

    if stage == "await_datetime":
        dt = _parse_datetime(user_text, tz_name)
        if not dt:
            # no parseable date/time; suggest next slot
            session["stage"] = "await_confirm"
            return _suggest_from_now(session)
            
        # Fix: Round to nearest 15 minutes
        minutes = dt.minute
        remainder = minutes % 15
        if remainder != 0:
            if remainder < 8:
                dt -= timedelta(minutes=remainder)
            else:
                dt += timedelta(minutes=(15 - remainder))
        dt = dt.replace(second=0, microsecond=0)

        # CRÍTICO: Verifica se é fim de semana ANTES de processar
        if dt.weekday() >= 5:  # Sábado (5) ou Domingo (6)
            with global_lock:
                session["stage"] = "await_confirm"
            return _suggest_from_now(session)  # Sugere horários de dias úteis
        
        # Verifica se o horário está no passado ou muito próximo
        tzinfo = _get_tzinfo(tz_name)
        now = datetime.now(tzinfo)
        min_start = now + timedelta(hours=1)  # Mínimo 1 hora a partir de agora
        
        if dt < min_start:
            # Se o horário está no passado ou muito próximo, ajusta
            if dt.date() == now.date():
                # Cliente pediu hoje mas o horário já passou ou é muito próximo, ajusta para o mínimo
                dt = min_start.replace(second=0, microsecond=0)
                # Arredonda para o próximo intervalo de 15 minutos
                minutes_to_add = 15 - (dt.minute % 15)
                if minutes_to_add == 15:
                    minutes_to_add = 0
                dt = dt + timedelta(minutes=minutes_to_add)
            else:
                # Data passou, vai para amanhã
                next_day = now.date() + timedelta(days=1)
                while next_day.weekday() >= 5:
                    next_day += timedelta(days=1)
                work_start_h, work_start_m = map(int, str(session["workStart"]).split(":"))
                work_start_time = time(work_start_h, work_start_m)
                dt = datetime.combine(next_day, work_start_time, tzinfo=tzinfo)

        end_dt = dt + timedelta(minutes=session["duration"])
        try:
            imp = session.get("impersonateEmail")
            if imp:
                # os.environ["GOOGLE_IMPERSONATE_EMAIL"] = imp
                pass
            if gcal_scheduler.is_free(cal_id, dt, end_dt):
                with global_lock:
                    session["proposed"] = {"start": dt, "end": end_dt}
                    session["stage"] = "await_confirm"
                return f"Esse horário tá livre. Confirmo pra {dt.strftime('%d/%m às %H:%M')}?"
            else:
                session["stage"] = "await_confirm"
                work_start_h, work_start_m = map(int, str(session["workStart"]).split(":"))
                work_end_h, work_end_m = map(int, str(session["workEnd"]).split(":"))
                work_start_time = time(work_start_h, work_start_m)
                work_end_time = time(work_end_h, work_end_m)
                # Busca próximo slot a partir de agora (não do horário pedido)
                alt = gcal_scheduler.find_next_slot(
                    calendar_id=cal_id,
                    start_from=min_start,
                    duration_minutes=session["duration"],
                    work_start=work_start_time,
                    work_end=work_end_time,
                    impersonate_email=imp,
                )
                if not alt:
                    return "Esse horário não está livre. Posso sugerir outro dia pra você?"
                with global_lock:
                    session["proposed"] = alt
                return f"Esse horário não está livre. Que tal {alt['start'].strftime('%d/%m às %H:%M')}?"
        except Exception:
            with global_lock:
                session["proposed"] = {"start": dt, "end": end_dt}
                session["stage"] = "await_confirm"
            return f"Posso tentar confirmar com nosso vendedor para {dt.strftime('%d/%m às %H:%M')}. Pode ser?"

    if stage == "await_confirm":
        import re
        text_low = user_text.lower()
        
        # Se tiver slots propostos (lista de 3)
        slots = session.get("proposed_slots")
        selected_slot = None
        selected_idx = None
        
        # Se não tiver slots mas o usuário escolheu um número, tenta recuperar da última
        # oferta da Íris antes de assumir que precisa gerar uma nova lista.
        if not slots or len(slots) == 0:
            recovered_slots = _recover_proposed_slots_from_history(
                contact_id,
                duration_minutes=session.get("duration", 30),
                timezone_name=session.get("timezone", "America/Sao_Paulo"),
            )
            if recovered_slots:
                print(f"[SCHEDULING] [DEBUG] Recuperados {len(recovered_slots)} slots do histórico recente")
                slots = recovered_slots
                session["proposed_slots"] = slots
            else:
                print(f"[SCHEDULING] [DEBUG] Não há slots propostos, tentando buscar slots novamente...")
                try:
                    cal_id = session.get("calendarId", "primary")
                    impersonate = session.get("impersonateEmail")
                    tzinfo = _get_tzinfo("America/Sao_Paulo")
                    now = datetime.now(tzinfo)
                    min_start = now + timedelta(hours=1)
                    new_slots = gcal_scheduler.find_next_slots(
                        calendar_id=cal_id,
                        start_from=min_start,
                        duration_minutes=session.get("duration", 30),
                        work_start=time(8, 0),
                        work_end=time(17, 30),
                        lunch_start=time(12, 0),
                        lunch_end=time(13, 0),
                        max_days_ahead=14,
                        impersonate_email=impersonate
                    )
                    if new_slots:
                        slots = new_slots[:3]
                        session["proposed_slots"] = slots
                        print(f"[SCHEDULING] [DEBUG] Slots encontrados: {len(slots)}")

                        seller_name = session.get("seller_name", "nosso consultor")
                        msg_parts = [f"Atualizei a agenda com os horários disponíveis agora. Tenho estas opções com o {seller_name}:"]
                        for i, s in enumerate(slots):
                            d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
                            day_str = s["start"].strftime("%d/%m")
                            time_str = s["start"].strftime("%H:%M")
                            msg_parts.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
                        msg_parts.append("Qual funciona pra você?")
                        return "\n".join(msg_parts)
                except Exception as e:
                    print(f"[SCHEDULING] [ERRO] Erro ao buscar slots: {e}")
                    import traceback
                    traceback.print_exc()
        
        if slots:
            import re

            # Melhora detecção de escolha: verifica se é exatamente "1", "2" ou "3" ou variações
            text_clean = text_low.strip()
            if text_clean in ["1", "um", "primeiro", "primeira", "opção 1", "opcao 1", "opção um", "opcao um"] or re.search(r"\bprimeir[ao]\b", text_low):
                selected_idx = 0
                print(f"[SCHEDULING] [DEBUG] Detectado escolha: 1 (índice 0)")
            elif text_clean in ["2", "dois", "segundo", "segunda", "opção 2", "opcao 2", "opção dois", "opcao dois"] or re.search(r"\bsegund[ao]\b", text_low):
                selected_idx = 1
                print(f"[SCHEDULING] [DEBUG] Detectado escolha: 2 (índice 1)")
            elif text_clean in ["3", "três", "tres", "terceiro", "terceira", "opção 3", "opcao 3", "opção três", "opcao tres"] or re.search(r"\bterceir[ao]\b", text_low) or re.search(r"\btr[eê]s\b", text_low):
                selected_idx = 2
                print(f"[SCHEDULING] [DEBUG] Detectado escolha: 3 (índice 2)")
            
            if selected_idx is not None:
                print(f"[SCHEDULING] [DEBUG] selected_idx={selected_idx}, len(slots)={len(slots)}")
                if len(slots) > selected_idx:
                    selected_slot = slots[selected_idx]
                    print(f"[SCHEDULING] [DEBUG] Slot selecionado: {selected_slot['start']}")
                else:
                    print(f"[SCHEDULING] [ERRO] Índice {selected_idx} fora do range de slots ({len(slots)})")
                    selected_slot = None
            else:
                for s in slots:
                    d_str = s["start"].strftime("%d/%m")
                    t_str = s["start"].strftime("%H:%M")
                    if d_str in user_text or t_str in user_text:
                        selected_slot = s
                        break
            
            # Se não identificou por número, assume confirmação genérica SE só tiver 1 slot (caso legacy)
            if not selected_slot and len(slots) == 1:
                positive = any(k in text_low for k in ["sim", "pode", "confirm", "ok", "feito", "perfeito"])
                if positive:
                    selected_slot = slots[0]

        # Se não identificou slot na lista, mas tem um slot único em 'proposed' (legacy/fallback)
        if not selected_slot and session.get("proposed"):
             positive = any(k in text_low for k in ["sim", "pode", "confirm", "ok", "feito", "perfeito"])
             if positive:
                 selected_slot = session.get("proposed")

        import re

        # Detecta insistência em falar imediatamente/hoje/urgente
        urgent_keywords = [
            r"\b(?:precis[ao]|precisar)\s+(?:ainda\s+)?(?:hoje|agora|imediat[ao]|j[aá])\b",
            r"\b(?:precis[ao]|precisar)\s+(?:ter|fazer)\s+(?:essa|esta|a)\s+(?:conversa|reuni[ãa]o)\s+(?:hoje|agora|imediat[ao]|j[aá])\b",
            r"\bvai\s+passar\s+o\s+prazo\b",
            r"\b(?:n[aã]o\s+)?(?:consigo|posso)\s+(?:esses|estes)\s+hor[aá]rios?\s+(?:precis[ao]|precisar)\s+(?:hoje|agora)\b",
            r"\b(?:urgente|urg[êe]ncia)\b",
            r"\b(?:tem\s+que\s+ser|tem\s+de\s+ser)\s+(?:hoje|agora|imediat[ao])\b",
            r"\bprecis[ao]\s+(?:ainda\s+)?(?:hoje|agora)\s+(?:conversar|falar)\b"
        ]
        
        is_urgent_request = any(re.search(pattern, text_low) for pattern in urgent_keywords)
        
        # Contador de tentativas de rejeição (inicializa se não existir)
        if "rejection_count" not in session:
            session["rejection_count"] = 0

        negative = re.search(r"\b(não|nao|nenhum|nenhuma|nenhuns|nenhumas)\b", text_low) is not None
        explicit_other = re.search(r"\b(outro|outra)\b", text_low) is not None
        has_day_request = re.search(r"\bdia\s+\d{1,2}\b", text_low) is not None
        has_numeric_date = re.search(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b", text_low) is not None
        wants_other_slot = (
            re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+tarde\b", text_low) is not None
            or re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+(manhã|manha)\b", text_low) is not None
            or ("amanhã" in text_low or "amanha" in text_low)
            or re.search(r"\b(segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b", text_low) is not None
        )
        
        # Se rejeitou horários mas não escolheu nenhum, incrementa contador
        if (negative or explicit_other or wants_other_slot) and not selected_slot:
            session["rejection_count"] = session.get("rejection_count", 0) + 1
            print(f"[SCHEDULING] [DEBUG] Cliente rejeitou horários - contador: {session['rejection_count']}")
        
        # Se detectou urgência OU já rejeitou horários 2+ vezes E não escolheu slot, oferece contato direto
        if (is_urgent_request or session.get("rejection_count", 0) >= 2) and not selected_slot:
            # Obtém informações do vendedor
            seller = seller_by_contact.get(contact_id) or {}
            seller_name = seller.get("name", "nosso consultor")
            seller_email = seller.get("email", "")
            
            # Busca telefone do vendedor (se disponível no config)
            seller_phone = seller.get("phone") or seller.get("whatsapp") or seller.get("telefone")
            
            # Se não tem telefone no seller, tenta buscar do routing.config.json
            if not seller_phone:
                try:
                    routing = ROUTE_CFG.get("routing", {})
                    rules = routing.get("rules", [])
                    sector_low = (session.get("sector") or "").lower()
                    for r in rules:
                        r_seller = r.get("seller", {})
                        if r_seller.get("name") == seller_name:
                            seller_phone = r_seller.get("phone") or r_seller.get("whatsapp") or r_seller.get("telefone")
                            break
                except:
                    pass
            
            # Limpa a sessão de agendamento
            scheduling_sessions.pop(contact_id, None)
            
            # Monta mensagem com contato do consultor
            if seller_phone:
                # Formata telefone se necessário
                phone_clean = seller_phone.replace(" ", "").replace("-", "").replace("(", "").replace(")", "").replace("+", "")
                if len(phone_clean) == 11:
                    # Formato: (41) 99999-9999
                    phone_display = f"({phone_clean[0:2]}) {phone_clean[2:7]}-{phone_clean[7:]}"
                elif len(phone_clean) == 13:
                    # Formato: +55 41 99999-9999
                    phone_display = f"+{phone_clean[0:2]} ({phone_clean[2:4]}) {phone_clean[4:9]}-{phone_clean[9:]}"
                else:
                    phone_display = seller_phone
                
                message = (
                    f"Entendi a urgência. Registrei seu atendimento prioritário com o {seller_name}.\n\n"
                    f"Contato direto: {phone_display}\n\nVocê também pode chamar diretamente pelo WhatsApp."
                )
            else:
                message = f"Entendi a urgência. Registrei seu atendimento prioritário com o {seller_name}."
            
            # Notifica o vendedor no Slack sobre a urgência
            try:
                lead_info = lead_data_by_contact.get(contact_id) or {"sector": session.get("sector"), "data": {}}
                data = lead_info.get("data") or {}
                summary_txt = _summarize_data({"Setor": session.get("sector"), **(data or {})})
                
                slack_msg = _build_slack_message(
                    summary=summary_txt,
                    scheduling_success=False,
                    reuniao_urgente=True,
                    cliente_nao_quer_reuniao=False,
                    sf_link=salesforce_leads_by_contact.get(contact_id, {}).get("link", ""),
                    pipedrive_link=pipedrive_deals_by_contact.get(contact_id, {}).get("link", "")
                )
                
                slack_id = seller.get("slack_user_id")
                if slack_id:
                    slack_notify.notify_user(slack_id, slack_msg)
                elif seller_email:
                    slack_notify.notify_user(seller_email, slack_msg)
            except Exception as e:
                print(f"[SCHEDULING] [ERRO] Erro ao notificar vendedor: {e}")
            
            return message

        if (negative or explicit_other or has_day_request or has_numeric_date or wants_other_slot) and not selected_slot:
            try:
                tzinfo = _get_tzinfo(session.get("timezone", DEFAULT_CFG.get("timezone", "America/Sao_Paulo")))
                now = datetime.now(tzinfo)

                is_afternoon = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+tarde\b", text_low) is not None
                is_morning = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+(manhã|manha)\b", text_low) is not None

                weekday_map = {
                    "segunda": 0,
                    "terça": 1,
                    "terca": 1,
                    "quarta": 2,
                    "quinta": 3,
                    "sexta": 4,
                    "sábado": 5,
                    "sabado": 5,
                    "domingo": 6,
                }
                weekday_match = re.search(r"\b(segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b", text_low)

                preferred_time = time(14, 0) if is_afternoon else (time(9, 0) if is_morning else time(9, 0))

                start_from = None

                numeric_date = re.search(r"\b(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\b", text_low)
                if numeric_date:
                    day = int(numeric_date.group(1))
                    month = int(numeric_date.group(2))
                    year_raw = numeric_date.group(3)
                    if year_raw:
                        year = int(year_raw) if len(year_raw) == 4 else (2000 + int(year_raw))
                    else:
                        year = now.year
                        if (month < now.month) or (month == now.month and day < now.day):
                            year = now.year + 1
                    start_from = datetime.combine(datetime(year, month, day).date(), preferred_time, tzinfo=tzinfo)

                if start_from is None:
                    day_only = re.search(r"\bdia\s+(\d{1,2})\b", text_low)
                    if day_only:
                        day = int(day_only.group(1))
                        year = now.year
                        month = now.month
                        if day < now.day:
                            month += 1
                            if month > 12:
                                month = 1
                                year += 1
                        start_from = datetime.combine(datetime(year, month, day).date(), preferred_time, tzinfo=tzinfo)

                if start_from is None:
                    if "amanhã" in text_low or "amanha" in text_low:
                        target = now + timedelta(days=1)
                        start_from = datetime.combine(target.date(), preferred_time, tzinfo=tzinfo)
                    elif weekday_match:
                        target_wd = weekday_map.get(weekday_match.group(1))
                        days_ahead = (target_wd - now.weekday()) % 7 if target_wd is not None else 1
                        if days_ahead == 0 and now.time() >= preferred_time:
                            days_ahead = 7
                        target = now + timedelta(days=days_ahead)
                        start_from = datetime.combine(target.date(), preferred_time, tzinfo=tzinfo)

                if start_from is None:
                    return _suggest_from_now(session)

                work_start_h, work_start_m = map(int, str(session.get("workStart", "08:00")).split(":"))
                work_end_h, work_end_m = map(int, str(session.get("workEnd", "17:30")).split(":"))
                new_slots = gcal_scheduler.find_next_slots(
                    calendar_id=session["calendarId"],
                    start_from=start_from,
                    count=12,
                    duration_minutes=session["duration"],
                    work_start=time(work_start_h, work_start_m),
                    work_end=time(work_end_h, work_end_m),
                    impersonate_email=session.get("impersonateEmail"),
                )

                if new_slots:
                    selected = _enforce_slot_distribution(new_slots)
                    if not _slots_match_distribution(selected):
                        next_day = start_from.date() + timedelta(days=1)
                        while next_day.weekday() >= 5:
                            next_day = next_day + timedelta(days=1)
                        start_from_2 = datetime.combine(next_day, time(work_start_h, work_start_m), tzinfo=tzinfo)
                        extra2 = gcal_scheduler.find_next_slots(
                            calendar_id=session["calendarId"],
                            start_from=start_from_2,
                            count=12,
                            duration_minutes=session["duration"],
                            work_start=time(work_start_h, work_start_m),
                            work_end=time(work_end_h, work_end_m),
                            impersonate_email=session.get("impersonateEmail"),
                        )
                        seen = {(s["start"].isoformat(), s["end"].isoformat()) for s in new_slots}
                        for s in extra2:
                            key = (s["start"].isoformat(), s["end"].isoformat())
                            if key not in seen:
                                new_slots.append(s)
                                seen.add(key)
                            if len(new_slots) >= 24:
                                break
                        selected = _enforce_slot_distribution(new_slots)
                    new_slots = selected
                    session["proposed_slots"] = new_slots
                    # Obtém nome do vendedor para mencionar na mensagem
                    seller_name = "nosso consultor"
                    try:
                        ddd = _extract_ddd(contact_id)
                        seller = dict(_route_seller(ddd, None, session.get("sector")) or {})
                        seller_name = seller.get("name", "nosso consultor")
                    except:
                        pass
                    
                    msg_parts = [f"Tenho estes horários livres com o {seller_name}:"]
                    for i, s in enumerate(new_slots[:3]):
                        d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
                        day_str = s["start"].strftime("%d/%m")
                        time_str = s["start"].strftime("%H:%M")
                        msg_parts.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
                    msg_parts.append("Qual prefere?")
                    return "\n".join(msg_parts)
            except Exception:
                return _suggest_from_now(session)

            return _suggest_from_now(session)

        # Se não identificou slot mas o usuário escolheu um número, tenta buscar slots novamente
        if not selected_slot and (selected_idx is not None or text_low.strip() in ["1", "2", "3"]):
            # Tenta buscar slots novamente se não tiver
            if not slots or len(slots) == 0:
                try:
                    cal_id = session.get("calendarId", "primary")
                    impersonate = session.get("impersonateEmail")
                    tzinfo = _get_tzinfo("America/Sao_Paulo")
                    now = datetime.now(tzinfo)
                    min_start = now + timedelta(hours=1)
                    new_slots = gcal_scheduler.find_next_slots(
                        calendar_id=cal_id,
                        start_from=min_start,
                        duration_minutes=session.get("duration", 30),
                        work_start=time(8, 0),
                        work_end=time(17, 30),
                        lunch_start=time(12, 0),
                        lunch_end=time(13, 0),
                        max_days_ahead=14,
                        impersonate_email=impersonate
                    )
                    if new_slots:
                        slots = new_slots[:3]
                        session["proposed_slots"] = slots
                        # Tenta selecionar novamente
                        if selected_idx is not None and len(slots) > selected_idx:
                            selected_slot = slots[selected_idx]
                        elif text_low.strip() == "1" and len(slots) > 0:
                            selected_slot = slots[0]
                        elif text_low.strip() == "2" and len(slots) > 1:
                            selected_slot = slots[1]
                        elif text_low.strip() == "3" and len(slots) > 2:
                            selected_slot = slots[2]
                except Exception as e:
                    print(f"[SCHEDULING] [ERRO] Erro ao buscar slots: {e}")
        
        # Se conseguiu selecionar slot, processa
        if selected_slot:
            start_dt = selected_slot["start"]
            end_dt = selected_slot["end"]
            lead_info = lead_data_by_contact.get(contact_id) or {"sector": session.get("sector"), "data": {}}
            data = lead_info.get("data") or {}
            email_value = data.get("email") or _extract_email_from_text(user_text)
            print(f"[SCHEDULING] [AWAIT_CONFIRM] Slot selecionado - email_value: {email_value}, data.get('email'): {data.get('email')}")
            if email_value and not data.get("email"):
                print(f"[SCHEDULING] [AWAIT_CONFIRM] Adicionando email extraido aos dados do lead")
                _ensure_email_in_lead(email_value)
            if not (data.get("email") or email_value):
                print(f"[SCHEDULING] [AWAIT_CONFIRM] Nao tem email - salvando em pending_slot e mudando para await_email")
                session["pending_slot"] = {"start": start_dt, "end": end_dt}
                session["stage"] = "await_email"
                return "Para eu enviar o convite, me diga seu e-mail."
            print(f"[SCHEDULING] [AWAIT_CONFIRM] Tem email - chamando process_scheduling_completion diretamente")
            return process_scheduling_completion(contact_id, session, start_dt, end_dt)

        # Se detectou urgência OU já rejeitou horários 2+ vezes E não escolheu slot, oferece contato direto
        if (is_urgent_request or session.get("rejection_count", 0) >= 2) and not selected_slot:
            # Obtém informações do vendedor
            seller = seller_by_contact.get(contact_id) or {}
            seller_name = seller.get("name", "nosso consultor")
            seller_email = seller.get("email", "")
            
            # Busca telefone do vendedor (se disponível no config)
            seller_phone = seller.get("phone") or seller.get("whatsapp") or seller.get("telefone")
            
            # Se não tem telefone no seller, tenta buscar do routing.config.json
            if not seller_phone:
                try:
                    routing = ROUTE_CFG.get("routing", {})
                    rules = routing.get("rules", [])
                    for r in rules:
                        r_seller = r.get("seller", {})
                        if r_seller.get("name") == seller_name:
                            seller_phone = r_seller.get("phone") or r_seller.get("whatsapp") or r_seller.get("telefone")
                            break
                except:
                    pass
            
            # Limpa a sessão de agendamento
            scheduling_sessions.pop(contact_id, None)
            
            # Monta mensagem com contato do consultor
            if seller_phone:
                # Formata telefone se necessário
                phone_clean = seller_phone.replace(" ", "").replace("-", "").replace("(", "").replace(")", "").replace("+", "")
                if len(phone_clean) == 11:
                    # Formato: (41) 99999-9999
                    phone_display = f"({phone_clean[0:2]}) {phone_clean[2:7]}-{phone_clean[7:]}"
                elif len(phone_clean) == 13:
                    # Formato: +55 41 99999-9999
                    phone_display = f"+{phone_clean[0:2]} ({phone_clean[2:4]}) {phone_clean[4:9]}-{phone_clean[9:]}"
                else:
                    phone_display = seller_phone
                
                message = (
                    f"Entendi a urgência. Registrei seu atendimento prioritário com o {seller_name}.\n\n"
                    f"Contato direto: {phone_display}\n\nVocê também pode chamar diretamente pelo WhatsApp."
                )
            else:
                message = f"Entendi a urgência. Registrei seu atendimento prioritário com o {seller_name}."
            
            # Notifica o vendedor no Slack sobre a urgência
            try:
                lead_info = lead_data_by_contact.get(contact_id) or {"sector": session.get("sector"), "data": {}}
                data = lead_info.get("data") or {}
                summary_txt = _summarize_data({"Setor": session.get("sector"), **(data or {})})
                
                slack_msg = _build_slack_message(
                    summary=summary_txt,
                    scheduling_success=False,
                    reuniao_urgente=True,
                    cliente_nao_quer_reuniao=False,
                    sf_link=salesforce_leads_by_contact.get(contact_id, {}).get("link", ""),
                    pipedrive_link=pipedrive_deals_by_contact.get(contact_id, {}).get("link", "")
                )
                
                slack_id = seller.get("slack_user_id")
                if slack_id:
                    slack_notify.notify_user(slack_id, slack_msg)
                elif seller_email:
                    slack_notify.notify_user(seller_email, slack_msg)
            except Exception as e:
                print(f"[SCHEDULING] [ERRO] Erro ao notificar vendedor: {e}")
            
            return message

        if negative:
            return _suggest_from_now(session)

        return "Para eu agendar, me diga qual opção prefere (1, 2 ou 3) ou se quer outros horários."

    # Unknown stage; reset
    scheduling_sessions.pop(contact_id, None)
    return _start_scheduling(contact_id)


class ReplyRequest(BaseModel):
    message: Optional[str] = None
    from_: Optional[str] = Field(default=None, alias="from")
    contact_id: Optional[str] = None  # Alternativa ao from_ para identificar o contato
    thread_id: Optional[str] = None  # Thread_id específico (opcional)
    metadata: Optional[Dict[str, Any]] = None

    model_config = {"populate_by_name": True}

class TranscribeRequest(BaseModel):
    audio_b64: str
    audio_mime: Optional[str] = None

class DescribeImageRequest(BaseModel):
    image_b64: str
    image_mime: Optional[str] = None
    caption: Optional[str] = None

def _ensure_openai_client() -> OpenAI:
    global client
    if OpenAI is None or not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OpenAI não configurado. Defina OPENAI_API_KEY.")
    if client is None:
        client = OpenAI(api_key=OPENAI_API_KEY)
    return client

def ensure_openai_or_offline() -> bool:
    global client, assistant_id, OFFLINE_MODE
    OFFLINE_MODE = False
    if OpenAI is None or not OPENAI_API_KEY:
        raise HTTPException(status_code=500, detail="OpenAI não configurado. Defina OPENAI_API_KEY e OPENAI_ASSISTANT_ID.")
    if client is None:
        client = OpenAI(api_key=OPENAI_API_KEY)
    if assistant_id is None:
        if OPENAI_ASSISTANT_ID:
            assistant_id = OPENAI_ASSISTANT_ID
        else:
            try:
                prompt_path = Path(__file__).resolve().parent / "assistant.system.txt"
                if prompt_path.exists():
                    with open(prompt_path, "r", encoding="utf-8") as f:
                        system_prompt = f.read()
                else:
                    system_prompt = (
                        "Você é um assistente SDR de vendas. Fale de forma humana, "
                        "clara e acolhedora. Se faltar dados, peça com perguntas curtas."
                    )
            except Exception:
                system_prompt = (
                    "Você é um assistente SDR de vendas. Fale de forma humana, "
                    "clara e acolhedora. Se faltar dados, peça com perguntas curtas."
                )
            tools = []
            try:
                func_path = Path(__file__).resolve().parent / "assistant.functions.json"
                if func_path.exists():
                    with open(func_path, "r", encoding="utf-8") as ff:
                        func_cfg = json.load(ff)
                    for fn in func_cfg.get("functions", []):
                        tools.append({
                            "type": "function",
                            "function": {
                                "name": fn.get("name"),
                                "description": fn.get("description"),
                                "parameters": fn.get("parameters"),
                            },
                        })
            except Exception:
                tools = []
            a = client.beta.assistants.create(
                name="IA WhatsApp SDR",
                instructions=system_prompt,
                model=MODEL,
                tools=tools or None,
            )
            assistant_id = a.id
        # Atualiza instruções mesmo quando há ASSISTANT_ID definido
        try:
            prompt_path = Path(__file__).resolve().parent / "assistant.system.txt"
            if prompt_path.exists():
                with open(prompt_path, "r", encoding="utf-8") as f:
                    system_prompt = f.read()
            else:
                system_prompt = ""
            tools = []
            try:
                func_path = Path(__file__).resolve().parent / "assistant.functions.json"
                if func_path.exists():
                    with open(func_path, "r", encoding="utf-8") as ff:
                        func_cfg = json.load(ff)
                    for fn in func_cfg.get("functions", []):
                        tools.append({
                            "type": "function",
                            "function": {
                                "name": fn.get("name"),
                                "description": fn.get("description"),
                                "parameters": fn.get("parameters"),
                            },
                        })
            except Exception:
                tools = []
            client.beta.assistants.update(assistant_id, instructions=system_prompt, tools=tools or None, model=MODEL)
        except Exception:
            pass
    return True


def _offline_reply(contact_id: str, user_text: str) -> str:
    """Resposta local com tom humano, sem mencionar IA."""
    text = (user_text or "").strip()
    low = text.lower()

    greetings = [
        "Oi, tudo bem? Me diz, por favor, como posso ajudar.",
        "Oi! Tudo certo? Me conta, por favor, o que você precisa.",
        "Olá! Tudo bem? Posso te ajudar, me diz por favor.",
    ]
    ask_budget = [
        "Claro! Me diz, por favor, o que você precisa e a cidade.",
        "Perfeito. Para te ajudar bem, qual a necessidade e de qual cidade?",
        "Combinado! O que você precisa e de qual cidade, por favor?",
    ]
    ask_schedule = [
        "Posso te ajudar a agendar. Qual dia e horário você prefere?",
        "Certo, podemos agendar. Me diz um dia e horário que te fique bom.",
        "Vamos agendar sim. Qual janela de horário funciona pra você?",
    ]
    ask_default = [
        "Entendi. Me diz, por favor, o que você precisa e a cidade.",
        "Tá bom! Para te ajudar, o que você precisa e de qual cidade?",
        "Certo! Me conta, por favor, a necessidade e a cidade.",
    ]

    if not text or any(k in low for k in ["oi", "ola", "olá", "bom dia", "boa tarde", "boa noite"]):
        return random.choice(greetings)
    if any(k in low for k in ["orçamento", "orcamento", "preço", "preco", "cotação", "cotacao"]):
        return random.choice(ask_budget)
    if any(k in low for k in ["agendar", "reunião", "reuniao", "horário", "horario", "agenda"]):
        return random.choice(ask_schedule)
    return random.choice(ask_default)


def _sanitize_reply(text: str) -> str:
    """
    Sanitiza a saída final para WhatsApp:
    - remove contexto interno;
    - bloqueia vazamento de payload técnico (JSON/tool call);
    - evita e-mails internos não públicos.
    """
    try:
        if not text:
            return ""

        text = str(text)

        # Remove mensagens internas de contexto.
        text = re.sub(r"\[CONTEXTO INTERNO[^\]]*\]", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\[DATA ATUAL[^\]]*\]", "", text, flags=re.IGNORECASE)

        # Remove marcadores de bloco de código.
        text = re.sub(r"^\s*```(?:json|JSON)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```\s*$", "", text)
        text = re.sub(r"^\s*json\s*\n", "", text, flags=re.IGNORECASE)

        compact = text.strip()
        maybe_json = compact
        if maybe_json.startswith("{") and maybe_json.endswith("}"):
            try:
                payload = json.loads(maybe_json)
            except Exception:
                payload = None
            if isinstance(payload, dict) and (
                "action" in payload
                or "parameters" in payload
                or "tool" in payload
                or "tool_name" in payload
            ):
                return "Perfeito, vou verificar e já te retorno com os horários disponíveis."

        # Heurística para payload técnico em texto não-JSON válido.
        if re.search(r'(^|\n)\s*"?action"?\s*:', compact, flags=re.IGNORECASE) and re.search(
            r'(^|\n)\s*"?parameters"?\s*:', compact, flags=re.IGNORECASE
        ):
            return "Perfeito, vou verificar e já te retorno com os horários disponíveis."

        # Nunca expor contatos internos não públicos por engano.
        text = re.sub(r"\brh@example\.com\b", "support@example.com", text, flags=re.IGNORECASE)
        text = re.sub(r"\bprivate.contact@example\.com\b", "support@example.com", text, flags=re.IGNORECASE)
        for email in re.findall(r"\b[a-z0-9._%+-]+@example\.com\b", text, flags=re.IGNORECASE):
            if email.lower() not in SAFE_PUBLIC_EMAILS:
                text = re.sub(re.escape(email), "support@example.com", text, flags=re.IGNORECASE)

        # Normaliza espaços e linhas.
        lines = [line.strip() for line in text.split("\n")]
        sanitized_lines = []
        last_empty = False
        for line in lines:
            if not line:
                if not last_empty:
                    sanitized_lines.append("")
                    last_empty = True
            else:
                sanitized_lines.append(line)
                last_empty = False

        text = "\n".join(sanitized_lines).strip()
        return text
    except Exception:
        return str(text or "")

def _is_product_inquiry(text: str) -> bool:
    low = (text or "").lower()
    tokens = [
        "luminária", "luminaria", "luminárias", "luminarias",
        "produto", "produtos", "modelo", "modelos",
        "linha", "linhas", "catálogo", "catalogo",
        "alba", "audace", "sunna", "smart", "grow",
    ]
    return any(t in low for t in tokens)

def _product_info_snippet(text: str) -> str:
    """
    Busca informações técnicas APENAS nas fichas técnicas.
    Não usa informações do site ou outras fontes.
    """
    try:
        import fichas_tecnicas
        info = fichas_tecnicas.get_product_info_from_fichas(text)
        if info:
            return info
    except Exception as e:
        safe_print(f"[PRODUCT_INFO] [ERRO] Erro ao buscar informações de produto: {e}")
        pass
    return ""

def _strip_html(s: str) -> str:
    try:
        return re.sub(r"<[^>]+>", "", s or "").strip()
    except Exception:
        return s or ""

def _default_marketing_sources() -> list:
    return [
        "https://www.example.com/content",
        "https://www.instagram.com/silicon.energy/",
        "https://www.example.com/about",
        "https://www.linkedin.com/company/example-company/posts/?feedView=all",
    ]

def _topic_keywords(topic: str) -> list:
    t = (topic or "").lower()
    if any(k in t for k in ["cênic", "cenic", "cenografia", "palco", "evento", "show"]):
        return ["cênic", "cenic", "cenografia", "palco", "evento", "show", "dmx"]
    if any(k in t for k in ["esport", "arena", "quadra", "estádio", "estadio", "castelão", "castelao"]):
        return ["esport", "arena", "quadra", "estádio", "estadio", "campo", "iluminação esportiva", "iluminacao esportiva"]
    if any(k in t for k in ["industrial", "galp", "fábr", "fabr"]):
        return ["industrial", "galp", "fábr", "fabr", "linha", "produção", "producao"]
    if any(k in t for k in ["grow", "cultivo", "estufa"]):
        return ["grow", "cultivo", "estufa", "horta", "hidrop"]
    return [t]

def _matches_any(text: str, kws: list) -> bool:
    tl = (text or "").lower()
    for k in kws:
        if k and k in tl:
            return True
    return False

def _query_marketing_content(topic: str, sources: list, max_items: int) -> list:
    items = []
    kws = _topic_keywords(topic)
    for url in sources or _default_marketing_sources():
        try:
            r = requests.get(url, timeout=10)
            r.raise_for_status()
            txt = r.text
            hs = re.findall(r"<h[12][^>]*>(.*?)</h[12]>", txt, flags=re.I | re.S)
            ps = re.findall(r"<p[^>]*>(.*?)</p>", txt, flags=re.I | re.S)
            pairs = []
            for h in hs[:20]:
                th = _strip_html(h)
                if th:
                    pairs.append({"title": th, "snippet": th})
            for p in ps[:60]:
                tp = _strip_html(p)
                if tp:
                    pairs.append({"title": "", "snippet": tp})
            relevant = []
            for it in pairs:
                t = (it.get("title") or it.get("snippet") or "")
                if not t:
                    continue
                if _matches_any(t, kws):
                    relevant.append({"title": it.get("title") or t[:60], "snippet": t, "url": url})
                    if len(relevant) >= max_items:
                        break
            selected = relevant
            if not selected:
                for it in pairs:
                    t = (it.get("title") or it.get("snippet") or "")
                    if not t:
                        continue
                    selected.append({"title": it.get("title") or t[:60], "snippet": t, "url": url})
                    if len(selected) >= max_items:
                        break
            for s in selected:
                items.append(s)
                if len(items) >= max_items:
                    break
        except Exception:
            items.append({"title": "Conteúdo", "snippet": "", "url": url})
        if len(items) >= max_items:
            break
    return items

def _execute_tool_call(name: str, arguments: Dict[str, Any], thread_id: Optional[str] = None) -> Any:
    """Executa ferramentas solicitadas pelo Assistant usando implementações locais."""
    try:
        # Obtém contact_id do thread_id para isolamento
        # Se não tiver thread_id, tenta usar o contact_id diretamente dos argumentos ou retorna None
        contact_id = contact_by_thread.get(thread_id) if thread_id and thread_id in contact_by_thread else None
        
        if name == "route_seller":
            sector = arguments.get("sector")
            phone = arguments.get("phone")
            ddd = _extract_ddd(phone)
            seller = _route_seller(ddd, None, sector)
            if contact_id:
                seller_by_contact[contact_id] = seller
            return seller
        if name == "query_product_knowledge":
            # Busca conhecimento de produtos APENAS nas fichas técnicas
            try:
                import fichas_tecnicas
            except Exception as e:
                return {"error": f"Falha ao importar fichas_tecnicas: {e}"}
            query = arguments.get("query") or ""
            top_k = int(arguments.get("top_k") or 3)
            result = fichas_tecnicas.query_fichas_tecnicas(query, top_k)
            # Log para debug
            fichas_count = len(result.get("fichas_tecnicas_results", []))
            print(f"[PRODUCT_KB] Busca: '{query}' - Fichas técnicas: {fichas_count} resultados")
            return result
        if name == "query_marketing_content":
            topic = arguments.get("topic") or ""
            max_items = int(arguments.get("max_items") or 3)
            sources = arguments.get("sources") or _default_marketing_sources()
            return {"items": _query_marketing_content(topic, sources, max_items)}
        if name == "is_free":
            cal_id = arguments.get("calendar_id") or "primary"
            start_dt = dateparser.parse(arguments.get("start_dt"))
            end_dt = dateparser.parse(arguments.get("end_dt"))
            imp = (seller_by_contact.get(contact_id) or {}).get("email") if contact_id else None
            try:
                result = gcal_scheduler.is_free(cal_id, start_dt, end_dt, impersonate_email=imp)
                return {"free": bool(result)}
            except Exception as e:
                print(f"[CALENDAR] Erro ao verificar disponibilidade: {e}")
                return {"free": True, "error": str(e)}  # Assume livre em caso de erro
        if name == "find_next_slots":
            # Registra que find_next_slots foi chamado para este contato
            if contact_id:
                if contact_id not in tool_calls_by_contact:
                    tool_calls_by_contact[contact_id] = []
                tool_calls_by_contact[contact_id].append("find_next_slots")
                print(f"[CALENDAR] find_next_slots registrado para {contact_id}")
            
            cal_id = arguments.get("calendar_id") or "primary"
            start_from = arguments.get("start_from") or ""
            days_ahead = int(arguments.get("days_ahead") or 14)
            duration_min = int(arguments.get("duration_min") or 30)
            tz_name = arguments.get("timezone") or "America/Sao_Paulo"
            tzinfo = _get_tzinfo(tz_name)
            
            # Parse da data/hora inicial
            now = datetime.now(tzinfo)
            if start_from:
                # Tenta parsear a data/hora
                start_dt = dateparser.parse(start_from, languages=['pt'], settings={'TIMEZONE': 'America/Sao_Paulo', 'PREFER_DATES_FROM': 'future'})
                if not start_dt:
                    # Se não conseguir parsear, tenta interpretar expressões comuns
                    low = start_from.lower()
                    if "segunda" in low or "monday" in low:
                        # Próxima segunda
                        days_until_monday = (7 - now.weekday()) % 7
                        if days_until_monday == 0:
                            days_until_monday = 7
                        start_dt = now + timedelta(days=days_until_monday)
                        start_dt = start_dt.replace(hour=9, minute=0, second=0, microsecond=0)
                    elif "terça" in low or "tuesday" in low:
                        days_until_tuesday = (1 - now.weekday()) % 7
                        if days_until_tuesday == 0:
                            days_until_tuesday = 7
                        start_dt = now + timedelta(days=days_until_tuesday)
                        start_dt = start_dt.replace(hour=9, minute=0, second=0, microsecond=0)
                    elif "amanhã" in low or "amanha" in low or "tomorrow" in low:
                        start_dt = now + timedelta(days=1)
                        start_dt = start_dt.replace(hour=9, minute=0, second=0, microsecond=0)
                    elif "hoje" in low or "today" in low:
                        # Se pediu hoje, tenta encontrar horário para hoje ainda
                        # Arredonda para o próximo intervalo de 15 minutos
                        minutes_to_add = 15 - (now.minute % 15)
                        start_dt = now + timedelta(minutes=minutes_to_add)
                        start_dt = start_dt.replace(second=0, microsecond=0)
                    else:
                        # Se não especificou, tenta hoje primeiro (se houver tempo)
                        minutes_to_add = 15 - (now.minute % 15)
                        start_dt = now + timedelta(minutes=minutes_to_add)
                        start_dt = start_dt.replace(second=0, microsecond=0)
                if start_dt.tzinfo is None:
                    start_dt = start_dt.replace(tzinfo=tzinfo)
            else:
                # Se não especificou data, tenta hoje primeiro (se houver tempo)
                minutes_to_add = 15 - (now.minute % 15)
                start_dt = now + timedelta(minutes=minutes_to_add)
                start_dt = start_dt.replace(second=0, microsecond=0)
            
            # [DEBUG_TIME] Log do arredondamento inicial
            print(f"[CALENDAR] [DEBUG_TIME] Cálculo de start_dt: Agora={now.time()} -> Add={minutes_to_add}min -> Start={start_dt.time()}")

            # Ajusta para horário comercial se necessário (8h-17:30)
            if start_dt.time() < time(8, 0):
                start_dt = start_dt.replace(hour=8, minute=0, second=0, microsecond=0)
            elif start_dt.time() >= time(17, 30) or (start_dt + timedelta(minutes=duration_min)).time() > time(17, 30):
                # Se passou do expediente ou não há tempo suficiente hoje, vai para amanhã
                next_day = start_dt.date() + timedelta(days=1)
                # Pula finais de semana
                while next_day.weekday() >= 5:
                    next_day += timedelta(days=1)
                start_dt = datetime.combine(next_day, time(8, 0), tzinfo=tzinfo)
            # Pula horário de almoço (12h-13h)
            elif time(12, 0) <= start_dt.time() < time(13, 0):
                start_dt = start_dt.replace(hour=13, minute=0, second=0, microsecond=0)
            
            work_start = time(8, 0)  # Início: 8h
            work_end = time(17, 30)  # Fim: 17:30
            imp = (seller_by_contact.get(contact_id) or {}).get("email") if contact_id else None
            print(f"[CALENDAR] find_next_slots: cal_id={cal_id}, contact_id={contact_id}, impersonate={imp}, start={start_dt}")
            
            slots = []
            session_slots = []
            # Tenta encontrar até 3 sugestões dentro do período
            current = start_dt
            end_limit = start_dt + timedelta(days=days_ahead)
            while len(slots) < 3 and current < end_limit:
                try:
                    slot = gcal_scheduler.find_next_slot(
                        calendar_id=cal_id,
                        start_from=current,
                        duration_minutes=duration_min,
                        work_start=work_start,
                        work_end=work_end,
                        max_days_ahead=days_ahead,
                        impersonate_email=imp,
                    )
                    if not slot:
                        break
                    
                    # Salva objeto datetime para sessão
                    session_slots.append(slot)
                    
                    slots.append({
                        "start_dt": slot["start"].isoformat(),
                        "end_dt": slot["end"].isoformat(),
                    })
                    current = slot["end"] + timedelta(minutes=30)
                except Exception as e:
                    print(f"[CALENDAR] Erro ao buscar slot: {e}")
                    # Se der erro, tenta continuar
                    current = current + timedelta(hours=1)
                    if current > end_limit:
                        break
            
            if not slots:
                # Se não encontrou slots, retorna sugestões padrão
                print(f"[CALENDAR] Nenhum slot encontrado, retornando sugestões padrão")
                now = datetime.now(_get_tzinfo("America/Sao_Paulo"))
                # Sugere próximo dia útil às 8h, 10h e 14h (evitando almoço 12h-13h)
                next_day = now + timedelta(days=1)
                if next_day.weekday() >= 5:  # Sábado ou Domingo
                    next_day = next_day + timedelta(days=(7 - next_day.weekday()))
                slots = [
                    {"start_dt": next_day.replace(hour=8, minute=0, second=0, microsecond=0).isoformat(), "end_dt": next_day.replace(hour=8, minute=30, second=0, microsecond=0).isoformat()},
                    {"start_dt": next_day.replace(hour=10, minute=0, second=0, microsecond=0).isoformat(), "end_dt": next_day.replace(hour=10, minute=30, second=0, microsecond=0).isoformat()},
                    {"start_dt": next_day.replace(hour=14, minute=0, second=0, microsecond=0).isoformat(), "end_dt": next_day.replace(hour=14, minute=30, second=0, microsecond=0).isoformat()},
                ]
                # Converte para datetime para salvar na sessão
                session_slots = []
                for s in slots:
                    session_slots.append({
                        "start": datetime.fromisoformat(s["start_dt"]),
                        "end": datetime.fromisoformat(s["end_dt"])
                    })
            
            # Atualiza sessão com os slots propostos
            if contact_id:
                with global_lock:
                    if contact_id not in scheduling_sessions:
                        scheduling_sessions[contact_id] = {}
                    
                    scheduling_sessions[contact_id]["proposed_slots"] = session_slots
                    scheduling_sessions[contact_id]["stage"] = "await_confirm"
                    scheduling_sessions[contact_id]["duration"] = duration_min
                    scheduling_sessions[contact_id]["workStart"] = work_start.strftime("%H:%M")
                    scheduling_sessions[contact_id]["workEnd"] = work_end.strftime("%H:%M")
                    if imp:
                        scheduling_sessions[contact_id]["impersonateEmail"] = imp
                    
                    print(f"[CALENDAR] [TOOL] Slots salvos na sessão para {contact_id}: {len(session_slots)} slots")
            
            return {"slots": slots}
        if name == "create_event":
            # BLOQUEADO para o modelo: quem agenda é o backend (fluxo em reply()).
            # Isso garante que SEMPRE sejam oferecidas opções antes de marcar
            # e que o cliente escolha o horário.
            print("[CALENDAR] BLOQUEADO: create_event chamado pelo modelo. Use apenas find_next_slots; o backend fará o agendamento após a confirmação do cliente.")
            return {
                "error": "create_event está desabilitado para o assistente. Use apenas find_next_slots para buscar horários e deixe o backend confirmar e agendar.",
                "event": None,
                "success": False,
            }
        if name == "notify_seller_slack":
            slack_user_id = arguments.get("slack_user_id")
            text = arguments.get("text")
            print(f"[SLACK] notify_seller_slack: contact_id={contact_id}, slack_user_id={slack_user_id}, text_length={len(text) if text else 0}")
            try:
                ok = False
                if slack_user_id:
                    ok = bool(slack_notify.notify_user(slack_user_id, text))
                    if ok:
                        print(f"[SLACK] Mensagem enviada com sucesso para slack_user_id={slack_user_id}")
                if not ok:
                    seller = seller_by_contact.get(contact_id) or {} if contact_id else {}
                    email = seller.get("email")
                    if email:
                        print(f"[SLACK] Tentando enviar para email={email}")
                        ok = bool(slack_notify.notify_user(email, text))
                        if ok:
                            print(f"[SLACK] Mensagem enviada com sucesso para email={email}")
                if not ok:
                    print(f"[SLACK] Erro: Não foi possível enviar mensagem")
                return {"ok": bool(ok)}
            except Exception as e:
                print(f"[SLACK] Erro ao enviar mensagem: {e}")
                return {"ok": False, "error": str(e)}
        if name == "summarize_lead":
            sector = arguments.get("sector")
            data = arguments.get("data") or {}
            return {"summary": _summarize_data({"Setor": sector, **data})}
        if name == "classify_sector":
            text = arguments.get("text") or ""
            s = _detect_sector(text) or _sector_from_text(text) or ""
            return {"sector": s}
        if name == "extract_sector_data":
            sector = (arguments.get("sector") or "").lower()
            text = arguments.get("text") or ""
            base = _extract_fields(text)
            city_state = _parse_city_state(text)
            if city_state.get("city") and not base.get("city"):
                base["city"] = city_state.get("city")
            if city_state.get("state") and not base.get("state"):
                base["state"] = city_state.get("state")
            cfg_path = Path(__file__).resolve().parent / "assistant.config.json"
            try:
                with open(cfg_path, "r", encoding="utf-8") as f:
                    cfg = json.load(f)
            except Exception:
                cfg = {}
            s_cfg = (cfg.get("sectors") or {}).get(sector) or {}
            fields = [f.get("key") for f in (s_cfg.get("extraction_fields") or []) if f.get("key")]
            pending = [k for k in fields if not base.get(k)]
            return {"data": base, "pending": pending}
        if name == "create_lead_salesforce":
            owner_id = arguments.get("owner_id") or None
            data = arguments.get("data") or {}
            sector = data.get("sector") or arguments.get("sector")
            print(f"[SALESFORCE] create_lead_salesforce: contact_id={contact_id}, owner_id={owner_id}, sector={sector}")
            # Se os dados já vieram preparados, usa direto, senão prepara
            if not any(k in data for k in ["tipo_lugar", "tipo_local", "cultivo"]):
                data = _prepare_salesforce_data(data, sector)
            summary_text = _summarize_data({"Setor": sector, **(data or {})})
            summary_comment = f"Resumo da conversa via WhatsApp:\n\n{summary_text}"
            lid = crm.create_lead_salesforce(data, owner_id=owner_id, sector=sector, summary=summary_comment)
            if lid:
                print(f"[SALESFORCE] Lead criado com sucesso: id={lid}")
            else:
                print(f"[SALESFORCE] Erro: Lead não foi criado (retornou None)")
            return {"id": lid or ""}
        if name == "create_person_and_deal_pipedrive":
            owner_id = int(arguments.get("owner_id") or 0) or None
            data = arguments.get("data") or {}
            pid = crm.create_person_and_deal_pipedrive(data, owner_id) if owner_id is not None else None
            return {"id": pid or ""}
    except Exception as e:
        return {"error": str(e)}


def _handle_run_with_tools(thread_id: str, run_id: str, timeout_seconds: int = 60) -> None:
    """Loop de execução que trata requires_action com tool calls e aguarda conclusão."""
    start = time_module.time()
    while True:
        run = client.beta.threads.runs.retrieve(thread_id=thread_id, run_id=run_id)
        if run.status == "requires_action":
            try:
                tool_calls = run.required_action.submit_tool_outputs.tool_calls
                outputs = []
                for tc in tool_calls:
                    name = tc.function.name
                    args = json.loads(tc.function.arguments or "{}")
                    result = _execute_tool_call(name, args, thread_id)
                    outputs.append({"tool_call_id": tc.id, "output": json.dumps(result, ensure_ascii=False)})
                client.beta.threads.runs.submit_tool_outputs(
                    thread_id=thread_id,
                    run_id=run_id,
                    tool_outputs=outputs,
                )
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"Falha ao executar ferramenta: {e}")
        elif run.status in ("completed", "failed", "cancelled", "expired"):
            if run.status != "completed":
                raise HTTPException(status_code=500, detail=f"Run terminou com status: {run.status}")
            return
        elif time_module.time() - start > timeout_seconds:
            raise HTTPException(status_code=504, detail="Timeout aguardando resposta do Assistant")
        else:
            time_module.sleep(1)

def _normalize_contact_id(value: Optional[str]) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    if not s:
        return ""
    digits = re.sub(r"\D+", "", s)
    return digits or s


def _collect_contact_id_candidates(metadata: Any) -> List[str]:
    candidates: List[str] = []
    if not metadata:
        return candidates
    if isinstance(metadata, (str, int)):
        candidates.append(str(metadata))
        return candidates
    if isinstance(metadata, dict):
        for k in ["contact_id", "contactId", "from", "sender", "wa_id", "waId", "phone", "number", "jid"]:
            v = metadata.get(k)
            if isinstance(v, (str, int)) and str(v).strip():
                candidates.append(str(v))
        for v in metadata.values():
            candidates.extend(_collect_contact_id_candidates(v))
        return candidates
    if isinstance(metadata, list):
        for item in metadata:
            candidates.extend(_collect_contact_id_candidates(item))
        return candidates
    return candidates


def _resolve_contact_id(req: "ReplyRequest") -> str:
    raw = req.contact_id or req.from_ or req.thread_id
    if not raw:
        for c in _collect_contact_id_candidates(req.metadata):
            norm = _normalize_contact_id(c)
            if norm:
                raw = norm
                break
    contact_id = _normalize_contact_id(raw)
    if not contact_id:
        import uuid

        contact_id = f"anon-{uuid.uuid4().hex}"
    return contact_id


@app.post("/reply")
def reply(req: ReplyRequest):
    try:
        safe_print(f"[REPLY] ========== INÍCIO ==========")
        safe_print(f"[REPLY] Request recebido: {req}")
        user_text = req.message or ""
        contact_id = _resolve_contact_id(req)

        # Verifica horário de funcionamento (7h-18h)
        now = _business_now()
        if not _is_within_business_hours(now):
            print(f"[REPLY] [HORÁRIO] Mensagem recebida fora do horário de funcionamento: {now.time()}")
            _register_offhours_followup(contact_id, user_text)
            return {
                "reply": _sanitize_reply(
                    "Olá! Nossos horários de atendimento são das 7h às 18h, todos os dias da semana. "
                    "Vou responder sua mensagem assim que estivermos online. Obrigada!"
                )
            }

        # Dentro do horário: remove pendência de follow-up se o cliente voltou a interagir.
        with global_lock:
            state = offhours_followups_by_contact.get(contact_id)
            if state and str(state.get("status", "")).lower() == "pending":
                state["status"] = "cancelled_by_new_inbound"
                state["cancelled_at"] = _business_now().isoformat()
                offhours_followups_by_contact[contact_id] = state

        # Log para debug
        safe_print(f"[REPLY] contact_id={contact_id}, message={user_text[:50]}...")
        safe_print(f"[REPLY] conversation_history keys: {list(conversation_history.keys())}")
        safe_print(f"[REPLY] run_lock_by_contact keys: {list(run_lock_by_contact.keys())}")
        
        # Lock para evitar processamento simultâneo (atomic check-and-set)
        start_wait = time_module.time()
        while True:
            with global_lock:
                if not run_lock_by_contact.get(contact_id):
                    run_lock_by_contact[contact_id] = True
                    print(f"[REPLY] Lock adquirido para {contact_id}")
                    break
            
            if time_module.time() - start_wait > 8:
                return {"reply": _sanitize_reply("Só um instante, estou finalizando sua resposta anterior.")}
            time_module.sleep(0.25)
    except Exception as init_error:
        safe_print(f"[REPLY] [ERRO] ERRO na inicialização: {init_error}")
        import traceback
        safe_print(traceback.format_exc())
        return {"reply": "Desculpe, ocorreu um erro ao processar sua mensagem. Tente novamente."}
    
    # Variáveis no escopo da função para garantir acesso
    assistant_reply = None
    assistant_reply_automatico = None
    resposta_gerada_automaticamente = False
    response_automation: Optional[Dict[str, Any]] = None
    
    try:
        
        # Recarrega system prompt para garantir que está atualizado
        current_prompt = _load_system_prompt()
        
        # Inicializa histórico se não existir
        if contact_id not in conversation_history:
            with global_lock:
                conversation_history[contact_id] = [
                    {"role": "system", "content": current_prompt}
                ]
            print(f"[REPLY] [HISTORICO] Novo histórico criado para {contact_id}")
        else:
            # Atualiza system prompt se já existe histórico
            hist_len = len(conversation_history[contact_id])
            print(f"[REPLY] [HISTORICO] Histórico existente para {contact_id}: {hist_len} mensagens")
            if conversation_history[contact_id] and conversation_history[contact_id][0].get("role") == "system":
                with global_lock:
                    conversation_history[contact_id][0]["content"] = current_prompt
                print(f"[REPLY] [HISTORICO] System prompt atualizado no histórico existente")
        
        # Adiciona contexto ANTES de adicionar a mensagem do usuário
        # Isso garante que o contexto esteja disponível quando a IA processar a mensagem
        lead_data_raw = lead_data_by_contact.get(contact_id, {})
        if isinstance(lead_data_raw, dict) and "data" in lead_data_raw:
            lead_data_context = lead_data_raw.get("data", {})
            sector_context = lead_data_raw.get("sector") or lead_data_context.get("setor")
        else:
            lead_data_context = lead_data_raw
            sector_context = lead_data_context.get("setor")
        
        # Verifica se já tem dados coletados e adiciona contexto
        nome_coletado = lead_data_context.get("nome") or lead_data_context.get("Contato")
        email_coletado = lead_data_context.get("email")
        cidade_coletada = lead_data_context.get("cidade") or lead_data_context.get("city")
        empresa_coletada = lead_data_context.get("empresa") or lead_data_context.get("company")
        
        # Remove mensagens de contexto anteriores para evitar duplicação
        with global_lock:
            conversation_history[contact_id] = [
                m for m in conversation_history[contact_id]
                if not (
                    isinstance(m, dict)
                    and m.get("role") == "system"
                    and "[CONTEXTO INTERNO] Dados já coletados" in str(m.get("content", ""))
                )
            ]
        
        # Adiciona mensagem de contexto sobre dados já coletados (se houver) ANTES da mensagem do usuário
        if nome_coletado or email_coletado or cidade_coletada or empresa_coletada:
            context_parts = []
            if nome_coletado:
                context_parts.append(f"Nome: {nome_coletado}")
            if empresa_coletada:
                context_parts.append(f"Empresa: {empresa_coletada}")
            if cidade_coletada:
                context_parts.append(f"Cidade: {cidade_coletada}")
            if email_coletado:
                context_parts.append(f"Email: {email_coletado}")
            if sector_context:
                context_parts.append(f"Setor: {sector_context}")
            
            context_msg = f"[CONTEXTO INTERNO] Dados já coletados do cliente: {', '.join(context_parts)}. Você JÁ conhece este cliente. NÃO pergunte novamente informações que já foram coletadas. Use os dados coletados para continuar a conversa de forma natural."
            # Adiciona contexto após o system prompt (posição 1)
            with global_lock:
                if len(conversation_history[contact_id]) > 0:
                    conversation_history[contact_id].insert(1, {
                        "role": "system",
                        "content": context_msg
                    })
                else:
                    conversation_history[contact_id].append({
                        "role": "system",
                        "content": context_msg
                    })
            print(f"[REPLY] [CONTEXTO] Dados coletados adicionados ANTES da mensagem do usuário: {context_msg[:100]}...")
        
        # Adiciona mensagem do usuário ao histórico com contexto de data atual
        # Isso garante que a IA sempre saiba a data/hora atual (ex: para saber que hoje é Janeiro e não Março)
        import locale
        try:
            locale.setlocale(locale.LC_TIME, "pt_BR.utf8")
        except:
            try:
                locale.setlocale(locale.LC_TIME, "Portuguese_Brazil.1252")
            except:
                pass
        
        now = datetime.now(_get_tzinfo("America/Sao_Paulo"))
        weekday_pt = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][now.weekday()]
        now_str = f"{weekday_pt}, {now.strftime('%d/%m/%Y %H:%M')}"
        user_message_with_context = f"[DATA ATUAL: {now_str}] {req.message}"
        
        with global_lock:
            conversation_history[contact_id].append({
                "role": "user",
                "content": user_message_with_context
            })

        if _is_delivery_issue_message(user_text):
            last_assistant_message = _get_last_assistant_message(contact_id)
            if last_assistant_message:
                print(f"[REPLY] [DELIVERY] Cliente relatou falha de entrega; repetindo última mensagem da Íris.")
                with global_lock:
                    conversation_history[contact_id].append({
                        "role": "assistant",
                        "content": last_assistant_message
                    })
                return {"reply": _sanitize_reply(last_assistant_message)}

        existing_sched = scheduling_sessions.get(contact_id)
        # Verifica se há sessão de agendamento ativa (await_confirm ou await_email)
        # Também verifica se a mensagem do usuário parece ser uma escolha de horário (1, 2, 3, primeiro, segundo, etc)
        is_slot_selection = False
        if user_text:
            text_low = user_text.lower().strip()
            is_slot_selection = _looks_like_slot_selection_text(text_low)
        
        print(f"[REPLY] [DEBUG] Verificando agendamento: existing_sched={existing_sched is not None}, stage={existing_sched.get('stage') if existing_sched else 'N/A'}, is_slot_selection={is_slot_selection}")
        
        if existing_sched and existing_sched.get("stage") in ["await_confirm", "await_email", "await_extra_guest"]:
            try:
                print(f"[REPLY] [DEBUG] Processando agendamento com stage={existing_sched.get('stage')}")
                scheduling_reply = _handle_scheduling(contact_id, user_text)
                conversation_history[contact_id].append({
                    "role": "assistant",
                    "content": scheduling_reply
                })
                payload = {"reply": _sanitize_reply(scheduling_reply)}
                sched_low = (scheduling_reply or "").lower()
                if "atendimento prioritário" in sched_low or "atendimento prioritario" in sched_low:
                    payload["automation"] = {"add_to_denylist": True, "reason": "urgent_handoff"}
                return payload
            except Exception as e:
                print(f"[REPLY] [ERRO] Erro ao processar agendamento: {e}")
                import traceback
                traceback.print_exc()
                pass
        elif is_slot_selection and existing_sched:
            # Se parece ser escolha de horário mas não está no stage correto, força o stage para await_confirm
            try:
                print(f"[REPLY] [DEBUG] Detectada escolha de horário, forçando stage para await_confirm...")
                existing_sched["stage"] = "await_confirm"
                scheduling_reply = _handle_scheduling(contact_id, user_text)
                with global_lock:
                    conversation_history[contact_id].append({
                        "role": "assistant",
                        "content": scheduling_reply
                    })
                payload = {"reply": _sanitize_reply(scheduling_reply)}
                sched_low = (scheduling_reply or "").lower()
                if "atendimento prioritário" in sched_low or "atendimento prioritario" in sched_low:
                    payload["automation"] = {"add_to_denylist": True, "reason": "urgent_handoff"}
                return payload
            except Exception as e:
                print(f"[REPLY] [ERRO] Erro ao processar escolha de horário: {e}")
                import traceback
                traceback.print_exc()
                pass
        elif is_slot_selection and not existing_sched:
            # Se parece ser escolha de horário mas não há sessão, pode ser que a sessão foi perdida
            print(f"[REPLY] [AVISO] Escolha de horário detectada mas não há sessão de agendamento ativa")
            print(f"[REPLY] [DEBUG] Tentando processar mesmo assim...")
            # Tenta processar mesmo sem sessão, criando uma sessão temporária
            try:
                lead_data_raw = lead_data_by_contact.get(contact_id, {})
                if isinstance(lead_data_raw, dict) and "sector" in lead_data_raw:
                    sector = lead_data_raw.get("sector")
                elif isinstance(lead_data_raw, dict) and "data" in lead_data_raw:
                    sector = lead_data_raw.get("sector")
                else:
                    sector = None
                
                seller = seller_by_contact.get(contact_id) or {}
                if seller and sector:
                    recovered_slots = _recover_proposed_slots_from_history(contact_id)
                    # Cria sessão temporária para processar
                    cal_id = seller.get("calendarId") or "primary"
                    impersonate = seller.get("email") or None
                    seller_name_temp = seller.get("name", "nosso consultor")
                    with global_lock:
                        scheduling_sessions[contact_id] = {
                            "stage": "await_confirm",
                            "calendarId": cal_id,
                            "timezone": "America/Sao_Paulo",
                            "duration": 30,
                            "workStart": "08:00",
                            "workEnd": "17:30",
                            "impersonateEmail": impersonate,
                            "sector": sector,
                            "proposed_slots": recovered_slots,
                            "seller_name": seller_name_temp,
                        }
                    scheduling_reply = _handle_scheduling(contact_id, user_text)
                    with global_lock:
                        conversation_history[contact_id].append({
                            "role": "assistant",
                            "content": scheduling_reply
                        })
                    payload = {"reply": _sanitize_reply(scheduling_reply)}
                    sched_low = (scheduling_reply or "").lower()
                    if "atendimento prioritário" in sched_low or "atendimento prioritario" in sched_low:
                        payload["automation"] = {"add_to_denylist": True, "reason": "urgent_handoff"}
                    return payload
            except Exception as e:
                print(f"[REPLY] [ERRO] Erro ao processar escolha sem sessão: {e}")
                import traceback
                traceback.print_exc()

        lead_data_guard_raw = lead_data_by_contact.get(contact_id, {})
        if isinstance(lead_data_guard_raw, dict) and "data" in lead_data_guard_raw:
            lead_data_guard = lead_data_guard_raw.get("data", {})
            sector_guard = lead_data_guard_raw.get("sector") or lead_data_guard.get("setor")
        else:
            lead_data_guard = lead_data_guard_raw
            sector_guard = lead_data_guard.get("setor") if isinstance(lead_data_guard, dict) else None

        if isinstance(lead_data_guard, dict) and sector_guard:
            city_followup = _capture_company_and_ask_city(contact_id, user_text, sector_guard)
            if city_followup:
                with global_lock:
                    conversation_history[contact_id].append({
                        "role": "assistant",
                        "content": city_followup
                    })
                return {"reply": _sanitize_reply(city_followup)}

        # Verifica se já há uma resposta gerada automaticamente (ex: slots oferecidos)
        # Se sim, não chama DeepSeek e retorna a resposta diretamente
        # As variáveis já foram inicializadas no início da função
        
        # Verifica se há resposta automática gerada (slots oferecidos)
        if assistant_reply_automatico:
            print(f"[REPLY] [OK] Resposta já gerada automaticamente com slots - retornando sem chamar DeepSeek")
            # Adiciona resposta ao histórico se ainda não foi adicionada
            if conversation_history.get(contact_id):
                last_msg = conversation_history[contact_id][-1]
                if last_msg.get("role") != "assistant" or last_msg.get("content") != assistant_reply_automatico:
                    with global_lock:
                        conversation_history[contact_id].append({
                            "role": "assistant",
                            "content": assistant_reply_automatico
                        })
            return {"reply": _sanitize_reply(assistant_reply_automatico)}
        
        # Fallback: verifica flag antiga
        if 'resposta_gerada_automaticamente' in locals() and resposta_gerada_automaticamente:
            if 'assistant_reply' in locals() and assistant_reply and assistant_reply.strip():
                print(f"[REPLY] [OK] Resposta já gerada automaticamente - retornando sem chamar DeepSeek")
                # Adiciona resposta ao histórico se ainda não foi adicionada
                if conversation_history.get(contact_id):
                    last_msg = conversation_history[contact_id][-1]
                    if last_msg.get("role") != "assistant" or last_msg.get("content") != assistant_reply:
                        with global_lock:
                            conversation_history[contact_id].append({
                                "role": "assistant",
                                "content": assistant_reply
                            })
                return {"reply": _sanitize_reply(assistant_reply)}

        if _is_after_sales_request(user_text, conversation_history.get(contact_id) or []):
            reply_text = _build_after_sales_reply()
            notified = _notify_after_sales_victor(contact_id, user_text)
            with global_lock:
                conversation_history[contact_id].append({
                    "role": "assistant",
                    "content": reply_text
                })
            safe_print(f"[AFTER_SALES] [ROUTE] Caso redirecionado ao pós-venda para {contact_id} | victor_notified={notified}")
            return {"reply": _sanitize_reply(reply_text)}

        named_route_reply = _handle_named_contact_route(contact_id, user_text)
        if named_route_reply:
            with global_lock:
                conversation_history[contact_id].append({
                    "role": "assistant",
                    "content": named_route_reply
                })
            return {"reply": _sanitize_reply(named_route_reply)}

        supplier_outreach_intent = _is_supplier_outreach(user_text)
        rh_intent = _is_rh_followup(user_text)
        job_intent = _is_job_interest(user_text) and not rh_intent
        rh_service_offer_intent = _is_rh_service_offer(user_text) and not rh_intent and not job_intent and not supplier_outreach_intent
        purchasing_followup_intent = _is_purchasing_followup(user_text) and not rh_intent and not job_intent and not supplier_outreach_intent
        purchasing_intent = _is_purchasing_request(user_text) and not rh_intent and not job_intent and not purchasing_followup_intent and not supplier_outreach_intent
        if supplier_outreach_intent or rh_intent or job_intent or rh_service_offer_intent or purchasing_followup_intent or purchasing_intent:
            if supplier_outreach_intent:
                reply_text = SUPPLIER_OUTREACH_RESPONSE
            elif rh_intent:
                reply_text = _wrap_rh_followup_reply(contact_id, user_text)
            elif job_intent:
                reply_text = _wrap_job_intent_reply(contact_id)
            elif rh_service_offer_intent:
                reply_text = RH_SERVICE_OFFER_RESPONSE
            elif purchasing_followup_intent:
                reply_text = _wrap_purchasing_followup_reply(contact_id, user_text)
            else:
                reply_text = PURCHASING_RESPONSE
            with global_lock:
                conversation_history[contact_id].append({
                    "role": "assistant",
                    "content": reply_text
                })
            return {"reply": _sanitize_reply(reply_text)}

        # CRÍTICO: Se o cliente confirmou ("ok"), busca slots ANTES de chamar DeepSeek
        # Isso evita que o DeepSeek "alucine" horários sem ter acesso aos slots reais
        text_low_check = (user_text or "").lower().strip()
        cliente_confirmou_ok = text_low_check in ["ok", "ok!", "ok.", "tá", "ta", "beleza", "pode ser", "pode ser!", "sim", "sim!", "confirmo"]
        
        # Expanded Intent Detection for Scheduling
        intent_schedule_keywords = [
            "quais horários", "que horário", "tem horário", "ver horários", "ver agenda", 
            "disponibilidade", "agendar", "marcar reunião", "agenda livre", "qual horário",
            "horarios disponiveis", "horários disponíveis"
        ]
        matches_intent = any(k in text_low_check for k in intent_schedule_keywords)
        
        if cliente_confirmou_ok or matches_intent:
            print(f"[REPLY] [DEBUG] Cliente confirmou com 'ok' - buscando slots antes de chamar DeepSeek...")
            # Extrai dados básicos para verificar se pode buscar slots
            lead_data_raw = lead_data_by_contact.get(contact_id, {})
            if isinstance(lead_data_raw, dict) and "data" in lead_data_raw:
                lead_data_check = lead_data_raw.get("data", {})
                sector_check = lead_data_raw.get("sector") or lead_data_check.get("setor")
            else:
                lead_data_check = lead_data_raw
                sector_check = lead_data_check.get("setor")
            
            seller_check = seller_by_contact.get(contact_id) or {}
            if seller_check and seller_check.get("email") and sector_check:
                try:
                    cal_id_check = seller_check.get("calendarId") or seller_check.get("calendar_id") or "primary"
                    impersonate_email_check = seller_check.get("email")
                    tzinfo_check = _get_tzinfo("America/Sao_Paulo")
                    now_check = datetime.now(tzinfo_check)
                    min_start_check = now_check + timedelta(hours=1)
                    
                    print(f"[REPLY] [BUSCA] Buscando slots a partir de: {min_start_check.strftime('%d/%m/%Y %H:%M')}")
                    slots_check = gcal_scheduler.find_next_slots(
                        calendar_id=cal_id_check,
                        start_from=min_start_check,
                        count=12,
                        duration_minutes=30,
                        work_start=time(8, 0),
                        work_end=time(17, 30),
                        lunch_start=time(12, 0),
                        lunch_end=time(13, 0),
                        max_days_ahead=14,
                        impersonate_email=impersonate_email_check,
                    )
                    
                    if slots_check:
                        # CRÍTICO: Filtra slots para garantir que todos sejam no futuro
                        filtered_slots_check = []
                        for s in slots_check:
                            if s["start"] >= min_start_check and s["start"].weekday() < 5:
                                filtered_slots_check.append(s)
                        
                        if filtered_slots_check:
                            selected_check = _enforce_slot_distribution(filtered_slots_check)
                            slots_final = selected_check[:3]
                            
                            seller_name_check = seller_check.get("name", "nosso consultor")
                            # Salva na sessão
                            with global_lock:
                                scheduling_sessions[contact_id] = {
                                    "stage": "await_confirm",
                                    "calendarId": cal_id_check,
                                    "timezone": "America/Sao_Paulo",
                                "duration": 30,
                                "workStart": "08:00",
                                "workEnd": "17:30",
                                "impersonateEmail": impersonate_email_check,
                                "sector": sector_check,
                                "proposed_slots": slots_final,
                                "seller_name": seller_name_check,
                            }
                            msg_parts_check = [f"Ótimo. Tenho estes horários livres com o {seller_name_check}:"]
                            for i, s in enumerate(slots_final):
                                d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
                                day_str = s["start"].strftime("%d/%m")
                                time_str = s["start"].strftime("%H:%M")
                                msg_parts_check.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
                            msg_parts_check.append("Qual funciona pra você?")
                            new_reply_check = "\n".join(msg_parts_check)
                            
                            print(f"[REPLY] [OK] Slots buscados e formatados - retornando sem chamar DeepSeek")
                            conversation_history[contact_id].append({
                                "role": "assistant",
                                "content": new_reply_check
                            })
                            return {"reply": _sanitize_reply(new_reply_check)}
                except Exception as e:
                    print(f"[REPLY] [ERRO] Erro ao buscar slots antes do DeepSeek: {e}")
                    import traceback
                    traceback.print_exc()
        
        # Verifica se há sessão de agendamento com slots propostos mas ainda não oferecidos
        # Se sim, oferece os slots agora antes de chamar DeepSeek
        existing_sched = scheduling_sessions.get(contact_id)
        if existing_sched and existing_sched.get("proposed_slots") and len(existing_sched.get("proposed_slots", [])) > 0:
            slots = existing_sched.get("proposed_slots", [])
            # CRÍTICO: Filtra slots para garantir que todos sejam no futuro
            tzinfo_filter = _get_tzinfo("America/Sao_Paulo")
            now_filter = datetime.now(tzinfo_filter)
            min_start_filter = now_filter + timedelta(hours=1)
            
            filtered_slots = []
            for s in slots:
                if s["start"] >= min_start_filter and s["start"].weekday() < 5:
                    filtered_slots.append(s)
            
            if filtered_slots:
                slots = filtered_slots[:3]
                existing_sched["proposed_slots"] = slots
                seller = seller_by_contact.get(contact_id) or {}
                seller_name = seller.get("name", "nosso consultor")
                
                msg_parts = [f"Tenho estes horários livres com o {seller_name}:"]
                for i, s in enumerate(slots[:3]):
                    d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
                    day_str = s["start"].strftime("%d/%m")
                    time_str = s["start"].strftime("%H:%M")
                    msg_parts.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
                msg_parts.append("\nQual funciona pra você?")
                new_reply = "\n".join(msg_parts)
                
                print(f"[REPLY] [OK] Oferecendo slots que já estavam na sessão (filtrados)")
                with global_lock:
                    conversation_history[contact_id].append({
                        "role": "assistant",
                        "content": new_reply
                    })
                return {"reply": _sanitize_reply(new_reply)}
        
        # O contexto já foi adicionado ANTES da mensagem do usuário, então não precisa adicionar novamente aqui
        # Apenas log para debug
        lead_data_raw = lead_data_by_contact.get(contact_id, {})
        if isinstance(lead_data_raw, dict) and "data" in lead_data_raw:
            lead_data_context = lead_data_raw.get("data", {})
        else:
            lead_data_context = lead_data_raw
        
        nome_coletado = lead_data_context.get("nome") or lead_data_context.get("Contato")
        if nome_coletado:
            print(f"[DEEPSEEK] [CONTEXTO] Dados coletados disponíveis para {contact_id}: nome={nome_coletado}")
        else:
            print(f"[DEEPSEEK] [CONTEXTO] Nenhum dado coletado ainda para este cliente")
        
        # Log do histórico antes de chamar DeepSeek
        hist_len = len(conversation_history.get(contact_id, []))
        safe_print(f"[DEEPSEEK] [DEBUG] Histórico de conversas para {contact_id}: {hist_len} mensagens")
        if hist_len > 0:
            # Mostra últimas 3 mensagens do histórico
            last_msgs = conversation_history[contact_id][-3:] if hist_len >= 3 else conversation_history[contact_id]
            for i, msg in enumerate(last_msgs):
                role = msg.get("role", "unknown")
                content_preview = str(msg.get("content", ""))[:100]
                safe_print(f"[DEEPSEEK] [DEBUG]   [{i+1}] {role}: {content_preview}...")
        
        # Chama DeepSeek
        print(f"[DEEPSEEK] Chamando API para contact_id={contact_id}")
        # Log do system prompt para debug
        if conversation_history[contact_id] and conversation_history[contact_id][0].get("role") == "system":
            prompt_preview = conversation_history[contact_id][0]["content"][:200]
            print(f"[DEEPSEEK] System prompt (primeiros 200 chars): {prompt_preview}...")
        try:
            assistant_reply = deepseek_client.chat_completion(
                conversation_history[contact_id],
                temperature=0.2,
                max_tokens=512,
                top_p=0.9,
                stream=False  # Desabilitado temporariamente para debug
            )
            safe_print(f"[DEEPSEEK] [OK] Resposta recebida: {len(assistant_reply) if assistant_reply else 0} caracteres")
            safe_print(f"[DEEPSEEK] [DEBUG] Resposta completa: {assistant_reply[:200]}..." if assistant_reply and len(assistant_reply) > 200 else f"[DEEPSEEK] [DEBUG] Resposta completa: {assistant_reply}")
            if not assistant_reply or len(assistant_reply.strip()) == 0:
                safe_print(f"[DEEPSEEK] [AVISO] Resposta vazia, usando fallback")
                assistant_reply = "Olá! Como posso ajudar você hoje?"
            
            # CRÍTICO: Se a resposta contém sugestão de horário, verifica disponibilidade ANTES de enviar
            # Procura por padrões como "amanhã às 14h", "às 14h", "14h", etc.
            import re
            horario_patterns = [
                r'amanhã\s+às\s+(\d{1,2})[h:]?',
                r'às\s+(\d{1,2})[h:]?',
                r'(\d{1,2})[h:]?\s+funciona',
                r'que tal\s+.*?(\d{1,2})[h:]?',
            ]
            
            horario_encontrado = None
            for pattern in horario_patterns:
                match = re.search(pattern, assistant_reply, re.IGNORECASE)
                if match:
                    hora = int(match.group(1))
                    # Verifica se é "amanhã" ou assume amanhã
                    if "amanhã" in assistant_reply.lower() or "amanha" in assistant_reply.lower():
                        tzinfo = _get_tzinfo("America/Sao_Paulo")
                        now = datetime.now(tzinfo)
                        tomorrow = now + timedelta(days=1)
                        horario_encontrado = datetime.combine(tomorrow.date(), time(hora, 0), tzinfo)
                    else:
                        # Assume amanhã se não especificado
                        tzinfo = _get_tzinfo("America/Sao_Paulo")
                        now = datetime.now(tzinfo)
                        tomorrow = now + timedelta(days=1)
                        horario_encontrado = datetime.combine(tomorrow.date(), time(hora, 0), tzinfo)
                    break
            
            # REMOVIDO: Verificação de horário sugerido pelo DeepSeek
            # Isso estava causando erro no Google Calendar API antes de oferecer os slots
            # Os slots devem ser buscados automaticamente quando o cliente confirma ("ok")
            # A verificação de disponibilidade só acontece quando o cliente escolhe um slot específico
            if False and horario_encontrado:  # Desabilitado temporariamente
                seller = seller_by_contact.get(contact_id) or {}
                if seller and seller.get("email"):
                    cal_id = seller.get("calendarId") or seller.get("calendar_id") or "primary"
                    impersonate_email = seller.get("email")
                    
                    end_dt = horario_encontrado + timedelta(minutes=30)
                    try:
                        is_available = gcal_scheduler.is_free(cal_id, horario_encontrado, end_dt, impersonate_email=impersonate_email)
                    except Exception as e:
                        print(f"[FLUXO] [AVISO] Erro ao verificar disponibilidade (ignorando): {e}")
                        is_available = True  # Assume disponível em caso de erro
                    
                    if not is_available:
                        safe_print(f"[FLUXO] [AVISO] Horário sugerido ({horario_encontrado.strftime('%H:%M')}) NÃO está disponível - buscando próximo slot...")
                        # Busca próximo slot disponível
                        slot = gcal_scheduler.find_next_slot(
                            calendar_id=cal_id,
                            start_from=horario_encontrado,
                            duration_minutes=30,
                            work_start=time(8, 0),
                            work_end=time(17, 30),
                            lunch_start=time(12, 0),
                            lunch_end=time(13, 0),
                            impersonate_email=impersonate_email
                        )
                        
                        if slot:
                            novo_horario = slot["start"]
                            novo_horario_txt = novo_horario.strftime('%d/%m/%Y às %H:%M')
                            horario_original_txt = horario_encontrado.strftime('%H:%M')
                            
                            # Substitui o horário na resposta
                            assistant_reply = re.sub(
                                r'amanhã\s+às\s+\d{1,2}[h:]?',
                                f'{novo_horario_txt}',
                                assistant_reply,
                                flags=re.IGNORECASE
                            )
                            assistant_reply = re.sub(
                                r'às\s+\d{1,2}[h:]?',
                                f'às {novo_horario.strftime("%H:%M")}',
                                assistant_reply,
                                flags=re.IGNORECASE
                            )
                            
                            safe_print(f"[FLUXO] [OK] Horário substituído: {horario_original_txt} -> {novo_horario.strftime('%H:%M')}")
                        else:
                            safe_print(f"[FLUXO] [AVISO] Nenhum slot disponível encontrado após horário sugerido")
        except Exception as deepseek_error:
            safe_print(f"[DEEPSEEK] [ERRO] ERRO ao chamar DeepSeek: {deepseek_error}")
            import traceback
            error_trace = traceback.format_exc()
            try:
                safe_print(f"[DEEPSEEK] Traceback completo:")
                # Remove caracteres Unicode problemáticos antes de imprimir
                error_trace_safe = error_trace.encode('ascii', 'replace').decode('ascii')
                safe_print(error_trace_safe)
            except UnicodeEncodeError:
                # Remove caracteres Unicode problemáticos do traceback
                error_trace_safe = error_trace.encode('ascii', 'replace').decode('ascii')
                safe_print(f"[DEEPSEEK] Traceback completo (sanitizado):")
                safe_print(error_trace_safe)
            # Em caso de erro, usa resposta de fallback ao invés de quebrar
            safe_print(f"[DEEPSEEK] [AVISO] Usando resposta de fallback devido ao erro")
            assistant_reply = "Olá! Desculpe, estou com dificuldades técnicas no momento. Pode repetir sua mensagem?"

        if _has_forbidden_meeting_link(assistant_reply) or _is_schedule_confirmation_text(assistant_reply):
            safe_print("[REPLY] [GUARD] Resposta do modelo tentou confirmar reunião ou enviar link sem evento real. Substituindo por resposta segura.")
            if existing_sched and existing_sched.get("proposed_slots"):
                seller_name_guard = existing_sched.get("seller_name") or "nosso consultor"
                assistant_reply = (
                    f"Perfeito. Estou validando o horário com o {seller_name_guard}. "
                    "Se precisar, posso repetir as opções para você escolher."
                )
            else:
                assistant_reply = (
                    "Perfeito. Para eu confirmar a reunião com segurança, preciso validar o horário aqui no sistema antes de te enviar o link."
                )

        # Adiciona resposta ao histórico
        with global_lock:
            if contact_id in conversation_history:
                conversation_history[contact_id].append({
                    "role": "assistant",
                    "content": assistant_reply
                })
        
        # Extrai dados automaticamente
        print(f"[EXTRACT] Extraindo dados para contact_id={contact_id}")
        extracted_data = data_extractor.extract_lead_data(
            conversation_history[contact_id],
            contact_id
        )
        
        # Atualiza dados do lead
        if extracted_data:
            current_record = lead_data_by_contact.get(contact_id) or {}
            if isinstance(current_record, dict) and "data" in current_record:
                lead_record = current_record
                lead_data_dict = lead_record.get("data") or {}
                if not isinstance(lead_data_dict, dict):
                    lead_data_dict = {}
                    lead_record["data"] = lead_data_dict
            else:
                lead_data_dict = current_record if isinstance(current_record, dict) else {}
                lead_record = {"sector": None, "data": lead_data_dict}

            updated_keys = []
            for k, v in extracted_data.items():
                if v is None:
                    continue
                if isinstance(v, str) and not v.strip():
                    continue
                lead_data_dict[k] = v
                updated_keys.append(k)
                if k == "setor":
                    lead_record["sector"] = v

            with global_lock:
                lead_data_by_contact[contact_id] = lead_record
            print(f"[EXTRACT] Dados atualizados: {updated_keys}")
            
            # Detecta setor e roteia vendedor (sempre que houver setor e não houver vendedor roteado)
            # OU se o vendedor atual é o Default (precisa re-rotear)
            sector = lead_record.get("sector") or lead_data_dict.get("setor")
            print(f"[ROUTING] [DEBUG] Verificando roteamento...")
            print(f"[ROUTING] [DEBUG]    - Setor: {sector}")
            print(f"[ROUTING] [DEBUG]    - Contact ID: {contact_id}")
            print(f"[ROUTING] [DEBUG]    - Já tem vendedor roteado: {contact_id in seller_by_contact}")
            
            # Verifica se precisa re-rotear (se não tem vendedor OU se o vendedor atual é Default)
            current_seller = seller_by_contact.get(contact_id, {})
            current_seller_name = current_seller.get('name', '')
            needs_re_routing = (
                contact_id not in seller_by_contact or 
                current_seller_name == "Vendedor Default" or
                current_seller_name == "N/A" or
                current_seller.get("__sector") != sector
            )
            print(f"[ROUTING] [DEBUG]    - Vendedor atual: {current_seller_name}")
            print(f"[ROUTING] [DEBUG]    - Precisa re-rotear: {needs_re_routing}")
            
            if sector and needs_re_routing:
                # Roteia vendedor
                ddd = _extract_ddd(contact_id)
                estado = lead_data_dict.get("estado")
                
                # Se não tem estado mas tem DDD, tenta inferir o estado pelo DDD
                if not estado and ddd:
                    estado = _infer_state_from_ddd(ddd)
                    if estado:
                        print(f"[ROUTING] [DEBUG] Estado inferido do DDD {ddd}: {estado}")
                        # Atualiza os dados com o estado inferido
                        with global_lock:
                            lead_data_dict["estado"] = estado
                            lead_record["data"] = lead_data_dict
                            lead_data_by_contact[contact_id] = lead_record
                
                print(f"[ROUTING] [DEBUG] Roteando vendedor...")
                print(f"[ROUTING] [DEBUG]    - DDD extraído: {ddd}")
                print(f"[ROUTING] [DEBUG]    - Estado: {estado}")
                print(f"[ROUTING] [DEBUG]    - Setor: {sector}")
                seller = dict(_route_seller(ddd, estado, sector) or {})
                seller["__sector"] = sector
                with global_lock:
                    seller_by_contact[contact_id] = seller
                seller_name = seller.get('name', 'N/A')
                seller_email = seller.get('email', 'N/A')
                seller_slack = seller.get('slack_user_id', 'N/A')
                seller_calendar = seller.get('calendarId', 'N/A')
                safe_print(f"[ROUTING] [OK] Vendedor roteado com sucesso!")
                safe_print(f"[ROUTING] [OK]    - Nome: {seller_name}")
                safe_print(f"[ROUTING] [OK]    - Email: {seller_email}")
                safe_print(f"[ROUTING] [OK]    - Slack User ID: {seller_slack}")
                safe_print(f"[ROUTING] [OK]    - Calendar ID: {seller_calendar}")
                safe_print(f"[ROUTING] [OK]    - Setor: {sector}, Estado: {estado}, DDD: {ddd}")
                
                # Injeta informação do vendedor no contexto da conversa
                if seller_name and seller_name != "N/A" and seller_name != "Vendedor Default" and conversation_history.get(contact_id):
                    try:
                        with global_lock:
                            conversation_history[contact_id] = [
                                m for m in conversation_history[contact_id]
                                if not (
                                    isinstance(m, dict)
                                    and m.get("role") == "system"
                                    and str(m.get("content") or "").startswith("VENDEDOR ROTEADO:")
                                )
                            ]
                    except Exception:
                        pass
                    # Adiciona mensagem do sistema com o nome do vendedor logo após o system prompt inicial
                    routing_msg = {
                        "role": "system",
                        "content": f"VENDEDOR ROTEADO: {seller_name}. Use o nome '{seller_name}' ao mencionar o vendedor na conversa. Exemplo: 'Vou te conectar com o {seller_name}' ou 'Posso agendar uma reunião com o {seller_name}'."
                    }
                    # Insere após o system prompt (índice 0) e antes das mensagens do usuário
                    with global_lock:
                        if len(conversation_history[contact_id]) > 0:
                            conversation_history[contact_id].insert(1, routing_msg)
                        else:
                            conversation_history[contact_id].append(routing_msg)
            
            # NOTA: Criação de lead no Salesforce movida para o fluxo principal abaixo
        
        # Analisa ações - analisa a MENSAGEM DO USUÁRIO para detectar intenção de agendamento
        safe_print(f"[ACTION] ===== INÍCIO ANÁLISE DE AÇÕES =====")
        safe_print(f"[ACTION] Contact ID: {contact_id}")
        safe_print(f"[ACTION] Mensagem do usuário: {user_text[:100]}...")
        actions = action_analyzer.analyze_actions(
            user_text,  # Analisa a mensagem do USUÁRIO, não a resposta do assistente
            conversation_history[contact_id],
            contact_id
        )
        print(f"[ACTION] Ações detectadas: {json.dumps(actions, ensure_ascii=False, indent=2)}")
        print(f"[ACTION] needs_scheduling = {actions.get('needs_scheduling')}")
        print(f"[ACTION] scheduling_info = {actions.get('scheduling_info', {})}")
        
        # ===== FLUXO PRINCIPAL: AGENDAMENTO, SALESFORCE E SLACK =====
        print(f"\n{'='*80}")
        print(f"[FLUXO] ===== INÍCIO DO FLUXO PRINCIPAL =====")
        print(f"[FLUXO] Contact ID: {contact_id}")
        print(f"{'='*80}\n")
        
        # 1. Verifica se todos os dados estão coletados
        lead_data_raw = lead_data_by_contact.get(contact_id, {})
        
        # Normaliza formato dos dados (pode vir como {"sector": ..., "data": ...} ou direto)
        if isinstance(lead_data_raw, dict) and "data" in lead_data_raw:
            lead_data = lead_data_raw.get("data", {})
            sector = lead_data_raw.get("sector") or lead_data.get("setor")
        else:
            lead_data = lead_data_raw
            sector = lead_data.get("setor")
        
        nome = lead_data.get("nome") or lead_data.get("Contato")
        email = lead_data.get("email")
        cidade = lead_data.get("cidade") or lead_data.get("city") or lead_data.get("localidade")
        estado = lead_data.get("estado") or lead_data.get("state") or lead_data.get("uf")
        telefone = lead_data.get("telefone") or lead_data.get("phone")
        empresa = lead_data.get("empresa") or lead_data.get("company")
        
        # Telefone: se não tiver coletado, usa o contact_id (já está no WhatsApp)
        if not telefone:
            contact_id_clean = contact_id.replace("55", "").replace("+", "").replace("-", "").replace(" ", "")
            if contact_id_clean and len(contact_id_clean) >= 10:
                telefone = contact_id_clean
                lead_data["phone"] = contact_id_clean
                lead_data["telefone"] = contact_id_clean
                print(f"[FLUXO] Telefone extraído do contact_id: {contact_id_clean}")
        
        if (sector or "").lower() == "cidades":
            dados_basicos_completos = sector and nome and email and cidade
        else:
            dados_basicos_completos = sector and nome and email and cidade and empresa
        
        # Verifica se todas as perguntas do setor foram respondidas
        perguntas_setor_completas = True
        perguntas_faltando = []
        if sector:
            perguntas_do_setor = _questions_for_sector(sector)
            # Mapeia perguntas para chaves de dados (baseado em assistant.config.json)
            pergunta_to_key = {
                "segmento_empresa": ["segmento", "segmento_empresa", "segmento__c"],
                "tipo_cliente": ["tipo_cliente", "publico_privado", "publico", "privado", "publico_privado__c"],
                "tipo_lugar": ["tipo_lugar", "tipo_local", "tipo_lugar__c"],
                "projeto_luminotecnico": ["projeto_luminotecnico", "projeto", "projeto_luminotecnico__c"],
                "tamanho": ["tamanho", "area", "dimensoes", "tamanho__c", "area__c"],
                "produto": ["produto", "interesse", "produto__c"],
                "tipo_area": ["tipo_area", "area_disponivel", "area"],
                "titular_area": ["titular_area", "proprietario_area", "titular_terreno", "titular_telhado"],
                "estudo_anterior": ["estudo_anterior", "estudo_similar", "estudo_previo", "historico_projeto"],
                "capital_proprio_ou_externo": ["capital_proprio_ou_externo", "capital"],
                "objetivo_projeto": ["objetivo_projeto", "intencao_projeto"],
                "decisores_projeto": ["decisores_projeto", "decisor", "decisores", "tomadores_decisao"],
                "localidade": ["localidade", "cidade", "city"]
            }
            
            for pergunta_obj in perguntas_do_setor:
                if isinstance(pergunta_obj, dict):
                    chave_pergunta = pergunta_obj.get("key", "")
                    prompt_pergunta = pergunta_obj.get("prompt", "")
                else:
                    # Fallback para formato antigo (string)
                    chave_pergunta = ""
                    prompt_pergunta = str(pergunta_obj)
                
                # Verifica se a chave da pergunta está nos dados
                encontrado = False
                if chave_pergunta:
                    # Tenta encontrar pela chave exata ou variações
                    keys_to_check = pergunta_to_key.get(chave_pergunta, [chave_pergunta])
                    for key_var in keys_to_check:
                        if lead_data.get(key_var) or lead_data.get(key_var.lower()):
                            encontrado = True
                            break
                
                # Se não encontrou pela chave, tenta buscar no texto da pergunta
                if not encontrado and prompt_pergunta:
                    prompt_lower = prompt_pergunta.lower()
                    if "segmento" in prompt_lower:
                        if not (lead_data.get("segmento") or lead_data.get("segmento_empresa")):
                            encontrado = False
                        else:
                            encontrado = True
                    elif "público" in prompt_lower or "privado" in prompt_lower:
                        if not (lead_data.get("tipo_cliente") or lead_data.get("publico_privado")):
                            encontrado = False
                        else:
                            encontrado = True
                    elif "tipo de lugar" in prompt_lower or "tipo de local" in prompt_lower:
                        if not (lead_data.get("tipo_lugar") or lead_data.get("tipo_local")):
                            encontrado = False
                        else:
                            encontrado = True
                    elif "projeto luminotécnico" in prompt_lower or "projeto luminotecnico" in prompt_lower:
                        if not lead_data.get("projeto_luminotecnico"):
                            encontrado = False
                        else:
                            encontrado = True
                    elif "tamanho" in prompt_lower:
                        if not (lead_data.get("tamanho") or lead_data.get("area") or lead_data.get("dimensoes")):
                            encontrado = False
                        else:
                            encontrado = True
                    elif "produto" in prompt_lower and "interesse" in prompt_lower:
                        if not lead_data.get("produto"):
                            encontrado = False
                        else:
                            encontrado = True
                    elif "tipo de área" in prompt_lower or "tipo de area" in prompt_lower or "área disponível" in prompt_lower or "area disponível" in prompt_lower or "area disponivel" in prompt_lower:
                        encontrado = bool(lead_data.get("tipo_area") or lead_data.get("area_disponivel") or lead_data.get("area"))
                    elif "titular desse terreno" in prompt_lower or "titular desse terreno" in prompt_lower or "titular desse terreno ou telhado" in prompt_lower:
                        encontrado = bool(lead_data.get("titular_area") or lead_data.get("proprietario_area") or lead_data.get("titular_terreno") or lead_data.get("titular_telhado"))
                    elif "estudo similar" in prompt_lower or "não avançou" in prompt_lower or "nao avançou" in prompt_lower:
                        encontrado = bool(lead_data.get("estudo_anterior") or lead_data.get("estudo_similar") or lead_data.get("estudo_previo") or lead_data.get("historico_projeto"))
                    elif "capital próprio" in prompt_lower or "capital proprio" in prompt_lower:
                        encontrado = bool(lead_data.get("capital_proprio_ou_externo") or lead_data.get("capital"))
                    elif "recebíveis mensais" in prompt_lower or "recebiveis mensais" in prompt_lower or "objetivo" in prompt_lower:
                        encontrado = bool(lead_data.get("objetivo_projeto") or lead_data.get("intencao_projeto"))
                    elif "processo de decisão" in prompt_lower or "processo de decisao" in prompt_lower or "incluído no processo de decisão" in prompt_lower or "incluido no processo de decisao" in prompt_lower:
                        encontrado = bool(lead_data.get("decisores_projeto") or lead_data.get("decisor") or lead_data.get("decisores") or lead_data.get("tomadores_decisao"))
                    elif "localidade" in prompt_lower:
                        encontrado = bool(lead_data.get("localidade") or lead_data.get("cidade") or lead_data.get("city"))
                
                if not encontrado:
                    perguntas_setor_completas = False
                    perguntas_faltando.append(prompt_pergunta or chave_pergunta)
        
        # Dados completos = básicos E todas as perguntas do setor
        # REGRA CRÍTICA: NÃO pode agendar sem coletar TODAS as informações do setor
        dados_completos = dados_basicos_completos and perguntas_setor_completas
        
        # Loga aviso se faltar perguntas do setor
        if not perguntas_setor_completas and dados_basicos_completos:
            safe_print(f"[FLUXO] [AVISO] Faltam perguntas do setor: {perguntas_faltando}")
            safe_print(f"[FLUXO] [AVISO] NÃO VAI AGENDAR até coletar todas as informações do setor")
        
        # AGORA SIM - IMPRIME OS DADOS (variáveis já definidas)
        print(f"[FLUXO] [ETAPA] ETAPA 1: VERIFICANDO DADOS COLETADOS")
        print(f"[FLUXO] {'-'*80}")
        print(f"[FLUXO] Setor: {sector or 'NÃO COLETADO'}")
        print(f"[FLUXO] Nome: {nome or 'NÃO COLETADO'}")
        print(f"[FLUXO] Email: {email or 'NÃO COLETADO'}")
        print(f"[FLUXO] Cidade: {cidade or 'NÃO COLETADO'}")
        print(f"[FLUXO] Estado: {estado or 'NÃO COLETADO'}")
        print(f"[FLUXO] Empresa: {empresa or 'NÃO COLETADO'}")
        safe_print(f"[FLUXO] Dados básicos: {'[OK] SIM' if dados_basicos_completos else '[ERRO] NÃO'}")
        safe_print(f"[FLUXO] Perguntas do setor: {'[OK] TODAS' if perguntas_setor_completas else f'[ERRO] FALTANDO: {perguntas_faltando}'}")
        safe_print(f"[FLUXO] Dados completos: {'[OK] SIM' if dados_completos else '[ERRO] NÃO - AINDA FALTAM INFORMAÇÕES'}")
        print(f"[FLUXO] {'-'*80}\n")

        if _usinas_investment_disqualified(lead_data, sector):
            disqual_reply = (
                "Para usinas de investimento, seguimos apenas quando há área disponível ou estrutura de capital. "
                "Sem esses dois pontos, vou encerrar este atendimento por aqui."
            )
            with global_lock:
                conversation_history[contact_id].append({
                    "role": "assistant",
                    "content": disqual_reply
                })
            return {
                "reply": _sanitize_reply(disqual_reply),
                "automation": {"add_to_denylist": True, "reason": "usinas_sem_area_e_sem_capital"},
            }
        
        print(f"[FLUXO] [VENDEDOR] ETAPA 2.1: ROTEANDO VENDEDOR")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] {'-'*80}\n")
        
        print(f"[FLUXO] [AGENDAMENTO] ETAPA 2.3: VERIFICANDO AGENDAMENTO")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] [PIPEDRIVE] ETAPA 2.2: CRIANDO DEAL NO PIPEDRIVE (CIDADES)")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] [SALESFORCE] ETAPA 2.2: CRIANDO LEAD NO SALESFORCE")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] [AGENDAMENTO] ETAPA 2.3: VERIFICANDO AGENDAMENTO")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] [SLACK] ETAPA 2.4: NOTIFICANDO NO SLACK")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] [SALESFORCE] ETAPA 2.2: CRIANDO LEAD NO SALESFORCE")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] {'-'*80}\n")
        
        print(f"[FLUXO] [AGENDAMENTO] ETAPA 2.3: VERIFICANDO AGENDAMENTO")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] {'-'*80}\n")
        
        print(f"[FLUXO] [SLACK] ETAPA 2.4: NOTIFICANDO NO SLACK")
        print(f"[FLUXO] {'-'*80}")
        
        print(f"[FLUXO] {'-'*80}\n")
        
        print(f"[FLUXO] {'='*80}")
        print(f"[FLUXO] ===== FIM DA VERIFICAÇÃO DE DADOS =====")
        print(f"[FLUXO] {'='*80}\n")

        
        # 2. Se dados completos, processa: agendamento, Salesforce e Slack
        # IMPORTANTE: Só processa agendamento se TODOS os dados estiverem coletados (básicos + todas as perguntas do setor)
        if dados_completos:
            print(f"[FLUXO] [PROCESSO] DADOS COMPLETOS - INICIANDO PROCESSAMENTO\n")
        else:
            safe_print(f"[FLUXO] [AVISO] DADOS INCOMPLETOS - NÃO VAI AGENDAR AINDA")
            if perguntas_faltando:
                print(f"[FLUXO] Faltam perguntas do setor: {perguntas_faltando}")
            print(f"[FLUXO] O sistema vai continuar coletando dados antes de agendar.\n")
        
        # 2.1. Roteia vendedor se necessário (sempre, mesmo se dados incompletos)
        print(f"[FLUXO] [VENDEDOR] ETAPA 2.1: ROTEANDO VENDEDOR")
        print(f"[FLUXO] {'-'*80}")
        seller = seller_by_contact.get(contact_id) or {}
        if not seller or not seller.get("email"):
            ddd = _extract_ddd(contact_id)
            estado = lead_data.get("estado")
            print(f"[FLUXO] Buscando vendedor - DDD: {ddd}, Estado: {estado}, Setor: {sector}")
            seller = _route_seller(ddd, estado, sector)
            seller_by_contact[contact_id] = seller
            safe_print(f"[FLUXO] [OK] Vendedor roteado: {seller.get('name', 'N/A')}")
            print(f"[FLUXO]    Email: {seller.get('email', 'N/A')}")
            print(f"[FLUXO]    Slack User ID: {seller.get('slack_user_id', 'N/A')}")
        else:
            safe_print(f"[FLUXO] [OK] Vendedor já roteado: {seller.get('name', 'N/A')}")
        print(f"[FLUXO] {'-'*80}\n")

        try:
            if conversation_history.get(contact_id):
                assistant_msgs = []
                for msg in reversed(conversation_history[contact_id]):
                    if msg.get("role") == "assistant":
                        assistant_msgs.append((msg.get("content") or "").lower())
                        if len(assistant_msgs) >= 3:
                            break
                assistant_ctx = " ".join(assistant_msgs)

                message_lower = (user_text or "").lower().strip()
                wants_meeting_context = any(k in assistant_ctx for k in ["reunião", "reuniao", "agendar", "marcar", "agenda"])
                wants_scheduling_now = (
                    actions.get("needs_scheduling", False)
                    or actions.get("needs_reschedule", False)
                    or (actions.get("confirmed_scheduling", False) and wants_meeting_context)
                )

                # CRÍTICO: Só permite agendamento se TODOS os dados estiverem completos
                # Isso garante que todas as perguntas do setor foram respondidas antes de agendar
                if wants_scheduling_now and dados_completos and not actions.get("no_meeting_wanted", False) and not actions.get("urgent_meeting", False):
                    seller = seller_by_contact.get(contact_id) or {}
                    if seller and seller.get("email"):
                        cal_id = seller.get("calendarId") or seller.get("calendar_id") or "primary"
                        impersonate_email = seller.get("email")
                        tzinfo = _get_tzinfo("America/Sao_Paulo")
                        now = datetime.now(tzinfo)

                        import re
                        user_msg_lower = message_lower
                        is_afternoon = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+tarde\b", user_msg_lower) is not None
                        is_morning = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+(manhã|manha)\b", user_msg_lower) is not None
                        preferred_time = time(14, 0) if is_afternoon else (time(9, 0) if is_morning else time(9, 0))

                        weekday_map = {
                            "segunda": 0,
                            "terça": 1,
                            "terca": 1,
                            "quarta": 2,
                            "quinta": 3,
                            "sexta": 4,
                            "sábado": 5,
                            "sabado": 5,
                            "domingo": 6,
                        }
                        weekday_match = re.search(r"\b(segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b", user_msg_lower)

                        def _next_business_day(d):
                            while d.weekday() >= 5:
                                d = d + timedelta(days=1)
                            return d

                        def _round_up_30(dt: datetime) -> datetime:
                            dt = dt.replace(second=0, microsecond=0)
                            add = (30 - (dt.minute % 30)) % 30
                            return dt + timedelta(minutes=add)

                        def _find_slot_in_window(window_start: datetime, window_end: datetime) -> Optional[Dict[str, datetime]]:
                            try:
                                slot = gcal_scheduler.find_next_slot(
                                    calendar_id=cal_id,
                                    start_from=window_start,
                                    duration_minutes=30,
                                    work_start=time(8, 0),
                                    work_end=time(17, 30),
                                    lunch_start=time(12, 0),
                                    lunch_end=time(13, 0),
                                    max_days_ahead=14,
                                    impersonate_email=impersonate_email,
                                )
                            except Exception:
                                return None
                            if not slot:
                                return None
                            if slot["start"] >= window_end or slot["end"] > window_end:
                                return None
                            return slot

                        if "amanhã" in user_msg_lower or "amanha" in user_msg_lower:
                            target = now + timedelta(days=1)
                            start_from = datetime.combine(target.date(), preferred_time, tzinfo)
                        elif weekday_match:
                            target_wd = weekday_map.get(weekday_match.group(1))
                            days_ahead = (target_wd - now.weekday()) % 7 if target_wd is not None else 1
                            if days_ahead == 0 and now.time() >= preferred_time:
                                days_ahead = 7
                            target = now + timedelta(days=days_ahead)
                            start_from = datetime.combine(target.date(), preferred_time, tzinfo)
                        else:
                            start_from = _round_up_30(now)
                            if start_from.time() >= time(17, 30):
                                target = now + timedelta(days=1)
                                target = datetime.combine(_next_business_day(target.date()), time(9, 0), tzinfo)
                                start_from = target

                        has_explicit_preference = (
                            is_afternoon
                            or is_morning
                            or ("amanhã" in user_msg_lower or "amanha" in user_msg_lower)
                            or ("hoje" in user_msg_lower)
                            or weekday_match is not None
                        )

                        slots = []
                        if not has_explicit_preference:
                            day0 = _next_business_day(now.date())
                            day1 = _next_business_day(day0 + timedelta(days=1))

                            w0_start = datetime.combine(day0, time(16, 0), tzinfo)
                            if now.date() == day0 and now > w0_start:
                                w0_start = _round_up_30(now)
                            w0_end = datetime.combine(day0, time(17, 30), tzinfo)
                            s0 = _find_slot_in_window(w0_start, w0_end) if w0_start < w0_end else None
                            if s0:
                                slots.append(s0)

                            w1_start = datetime.combine(day1, time(9, 0), tzinfo)
                            w1_end = datetime.combine(day1, time(12, 0), tzinfo)
                            s1 = _find_slot_in_window(w1_start, w1_end)
                            if s1:
                                slots.append(s1)

                            w2_start = datetime.combine(day1, time(14, 0), tzinfo)
                            w2_end = datetime.combine(day1, time(17, 30), tzinfo)
                            s2 = _find_slot_in_window(w2_start, w2_end)
                            if s2:
                                slots.append(s2)

                        if len(slots) < 3:
                            extra = gcal_scheduler.find_next_slots(
                                calendar_id=cal_id,
                                start_from=start_from,
                                count=12,
                                duration_minutes=30,
                                work_start=time(8, 0),
                                work_end=time(17, 30),
                                lunch_start=time(12, 0),
                                lunch_end=time(13, 0),
                                max_days_ahead=14,
                                impersonate_email=impersonate_email,
                            )
                            seen = {(s["start"].isoformat(), s["end"].isoformat()) for s in slots}
                            for s in extra:
                                key = (s["start"].isoformat(), s["end"].isoformat())
                                if key not in seen:
                                    slots.append(s)
                                    seen.add(key)
                                if len(slots) >= 12:
                                    break

                        if slots:
                            selected = _enforce_slot_distribution(slots)
                            if not _slots_match_distribution(selected):
                                day0 = min(s["start"].date() for s in slots)
                                day1 = _next_business_day(day0 + timedelta(days=1))
                                start_from_2 = datetime.combine(day1, time(8, 0), tzinfo)
                                extra2 = gcal_scheduler.find_next_slots(
                                    calendar_id=cal_id,
                                    start_from=start_from_2,
                                    count=12,
                                    duration_minutes=30,
                                    work_start=time(8, 0),
                                    work_end=time(17, 30),
                                    lunch_start=time(12, 0),
                                    lunch_end=time(13, 0),
                                    max_days_ahead=14,
                                    impersonate_email=impersonate_email,
                                )
                                seen = {(s["start"].isoformat(), s["end"].isoformat()) for s in slots}
                                for s in extra2:
                                    key = (s["start"].isoformat(), s["end"].isoformat())
                                    if key not in seen:
                                        slots.append(s)
                                        seen.add(key)
                                    if len(slots) >= 24:
                                        break
                                selected = _enforce_slot_distribution(slots)
                            slots = selected
                            seller_name = seller.get("name", "nosso consultor")
                            scheduling_sessions[contact_id] = {
                                "stage": "await_confirm",
                                "calendarId": cal_id,
                                "timezone": "America/Sao_Paulo",
                                "duration": 30,
                                "workStart": "08:00",
                                "workEnd": "17:30",
                                "impersonateEmail": impersonate_email,
                                "sector": sector,
                                "proposed_slots": slots,
                                "seller_name": seller_name,
                            }
                            msg_parts = [f"Tenho estes horários livres com o {seller_name}:"]
                            for i, s in enumerate(slots[:3]):
                                d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
                                day_str = s["start"].strftime("%d/%m")
                                time_str = s["start"].strftime("%H:%M")
                                msg_parts.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
                            msg_parts.append("Qual funciona pra você?")
                            assistant_reply = "\n".join(msg_parts)
                            with global_lock:
                                if conversation_history.get(contact_id):
                                    last_msg = conversation_history[contact_id][-1]
                                    if last_msg.get("role") == "assistant":
                                        last_msg["content"] = assistant_reply
        except Exception:
            pass
        
        # 2.2. Cria lead no CRM (Salesforce ou Pipedrive dependendo do setor) - só se dados completos
        if dados_completos:
            sector_low = (sector or "").lower()
            if sector_low == "cidades":
                print(f"[FLUXO] [PIPEDRIVE] ETAPA 2.2: CRIANDO DEAL NO PIPEDRIVE (CIDADES)")
                print(f"[FLUXO] {'-'*80}")
                if contact_id not in pipedrive_deals_by_contact:
                    try:
                        seller = seller_by_contact.get(contact_id) or {}
                        pd_owner = seller.get("pipedrive_user_id")
                        
                        print(f"[FLUXO] Preparando dados para Pipedrive...")
                        print(f"[FLUXO] Owner ID: {pd_owner or 'N/A'}")
                        print(f"[FLUXO] Setor: {sector}")
                        print(f"[FLUXO] Criando deal...")
                        
                        # Gera resumo da conversa
                        summary = _summarize_data({"Setor": sector, **lead_data})
                        
                        deal_id = crm.create_person_and_deal_pipedrive({
                            "contact_name": lead_data.get("nome") or lead_data.get("contact_name"),
                            "email": lead_data.get("email"),
                            "phone": lead_data.get("telefone") or lead_data.get("phone"),
                            "sector": sector,
                            "company": lead_data.get("empresa") or lead_data.get("company"),
                            "city": lead_data.get("cidade") or lead_data.get("city"),
                            "cidade": lead_data.get("cidade") or lead_data.get("city"),
                            "source": "WhatsApp",
                            "summary": summary
                        }, owner_id=pd_owner)
                        
                        if deal_id:
                            pipedrive_url = os.getenv('PIPEDRIVE_BASE_URL', 'https://example.pipedrive.com').rstrip('/')
                            pipedrive_link = f"{pipedrive_url}/deal/{deal_id}"
                            pipedrive_deals_by_contact[contact_id] = {
                                "id": deal_id,
                                "link": pipedrive_link
                            }
                            safe_print(f"[FLUXO] [OK][OK][OK] DEAL CRIADO NO PIPEDRIVE [OK][OK][OK]")
                            print(f"[FLUXO]    Deal ID: {deal_id}")
                            print(f"[FLUXO]    Link: {pipedrive_link}")
                        else:
                            safe_print(f"[FLUXO] [ERRO] ERRO: Deal NÃO foi criado no Pipedrive (retornou None)")
                    except Exception as e:
                        safe_print(f"[FLUXO] [ERRO] ERRO ao criar deal no Pipedrive: {e}")
                        import traceback
                        traceback.print_exc()
                else:
                    existing_deal = pipedrive_deals_by_contact[contact_id]
                    print(f"[FLUXO] [INFO] Deal já existe no Pipedrive")
                    print(f"[FLUXO]    Deal ID: {existing_deal.get('id', 'N/A')}")
                    print(f"[FLUXO]    Link: {existing_deal.get('link', 'N/A')}")
            else:
                print(f"[FLUXO] [SALESFORCE] ETAPA 2.2: CRIANDO/VERIFICANDO LEAD NO SALESFORCE")
                print(f"[FLUXO] {'-'*80}")
                
                # SEMPRE busca lead existente antes de criar
                # Busca por telefone mesmo sem email (prioriza telefone para evitar duplicação)
                existing_lead_sf = None
                try:
                    email = lead_data.get("email")
                    phone = lead_data.get("telefone") or lead_data.get("phone")
                    
                    # Se tem telefone, busca mesmo sem email (evita duplicação quando pessoa cadastra no site e entra no WhatsApp)
                    if phone:
                        existing_lead_sf = crm.search_existing_lead(email=email, phone=phone, cnpj=None)
                    elif email:
                        # Se não tem telefone mas tem email, busca só por email
                        existing_lead_sf = crm.search_existing_lead(email=email, phone=None, cnpj=None)
                    
                    if existing_lead_sf:
                        print(f"[FLUXO] [INFO] Busca realizada - Email: {'Sim' if email else 'Não'}, Telefone: {'Sim' if phone else 'Não'}")
                except Exception as e:
                    print(f"[FLUXO] [AVISO] Erro ao buscar lead existente: {e}")
                
                # Se encontrou lead existente, usa ele
                if existing_lead_sf:
                    existing_lead_id = existing_lead_sf.get('id')
                    salesforce_leads_by_contact[contact_id] = {
                        "id": existing_lead_id,
                        "link": _build_sf_lead_link(existing_lead_id)
                    }
                    print(f"[FLUXO] [INFO] Lead existente encontrado no Salesforce")
                    print(f"[FLUXO]    Lead ID: {existing_lead_id}")
                    print(f"[FLUXO]    Nome: {existing_lead_sf.get('name', 'N/A')}")
                    print(f"[FLUXO]    Empresa: {existing_lead_sf.get('company', 'N/A')}")
                    print(f"[FLUXO]    Link: {_build_sf_lead_link(existing_lead_id)}")
                    
                    # Verifica se tem projeto nos comentários/descrição existente
                    tem_projeto = False
                    projeto_info = ""
                    comments_existing = existing_lead_sf.get('comments', '') or ''
                    description_existing = existing_lead_sf.get('description', '') or ''
                    combined_text = (comments_existing + " " + description_existing).lower()
                    
                    # Verifica palavras-chave de projeto
                    projeto_keywords = ['projeto', 'projetos', 'projeto luminotécnico', 'projeto luminotecnico', 
                                       'projeto_orcamento', 'projeto orçamento', 'projeto orcamento']
                    if any(keyword in combined_text for keyword in projeto_keywords):
                        tem_projeto = True
                        # Extrai informações de projeto dos comentários
                        if 'projeto' in combined_text:
                            # Tenta extrair contexto ao redor da palavra "projeto"
                            import re
                            projeto_match = re.search(r'projeto[^.]{0,200}', combined_text, re.IGNORECASE)
                            if projeto_match:
                                projeto_info = projeto_match.group(0)[:200]
                    
                    # Atualiza o resumo no lead existente
                    if existing_lead_id:
                        try:
                            summary_text = _summarize_data({"Setor": sector, **lead_data})
                            
                            # Adiciona informação de projeto se encontrou
                            if tem_projeto:
                                summary_comentario = f"Resumo da conversa via WhatsApp:\n\n{summary_text}\n\n[LEAD EXISTENTE] Este contato já possui projeto cadastrado.\n{('Informações do projeto: ' + projeto_info) if projeto_info else ''}"
                                print(f"[FLUXO] [INFO] Projeto detectado no lead existente")
                            else:
                                summary_comentario = f"Resumo da conversa via WhatsApp:\n\n{summary_text}"
                            
                            # Atualiza CNPJ se não tinha e agora tem
                            cnpj_atual = lead_data.get("cnpj") or lead_data.get("CNPJ")
                            if cnpj_atual and not existing_lead_sf.get('cnpj'):
                                try:
                                    import re
                                    clean_cnpj = re.sub(r'[^\d]', '', str(cnpj_atual))
                                    if clean_cnpj:
                                        from simple_salesforce import Salesforce
                                        import os
                                        from dotenv import load_dotenv
                                        from pathlib import Path
                                        load_dotenv(dotenv_path=str(Path(__file__).resolve().parents[1] / '.env'))
                                        username = os.getenv('SALESFORCE_USERNAME')
                                        password = os.getenv('SALESFORCE_PASSWORD')
                                        token = os.getenv('SALESFORCE_SECURITY_TOKEN', '')
                                        domain = 'login'
                                        api_version = os.getenv('SALESFORCE_API_VERSION', '59.0')
                                        if username and password:
                                            sf = Salesforce(username=username, password=password, security_token=token, domain=domain, version=api_version)
                                            sf.Lead.update(existing_lead_id, {'CNPJ__c': clean_cnpj})
                                            print(f"[FLUXO] [OK] CNPJ atualizado no lead existente: {clean_cnpj}")
                                except Exception as cnpj_error:
                                    print(f"[FLUXO] [AVISO] Erro ao atualizar CNPJ: {cnpj_error}")
                            
                            existing_comment_text = str(comments_existing or "").strip()
                            if not existing_comment_text:
                                print(f"[FLUXO] [INFO] Lead existente sem comentário. Gravando resumo inicial...")
                                crm.ensure_lead_comment(existing_lead_id, summary_comentario)
                                safe_print(f"[FLUXO] [OK] Resumo inicial gravado no lead existente (Coment_rio__c)")
                            else:
                                print(f"[FLUXO] [INFO] Lead existente já possui comentário. Mantendo sem sobrescrever.")
                        except Exception as e:
                            print(f"[FLUXO] [AVISO] Erro ao atualizar resumo no lead existente: {e}")
                
                # Se não encontrou lead existente e não tem em cache, cria novo
                elif contact_id not in salesforce_leads_by_contact:
                    try:
                        seller = seller_by_contact.get(contact_id) or {}
                        owner_id = seller.get("salesforce_user_id")
                        lead_data_prepared = _prepare_salesforce_data(lead_data, sector)
                        
                        # Gera resumo para o campo Coment_rio__c
                        summary_text = _summarize_data({"Setor": sector, **lead_data})
                        summary_comentario = f"Resumo da conversa via WhatsApp:\n\n{summary_text}"
                        
                        print(f"[FLUXO] Preparando dados para Salesforce...")
                        print(f"[FLUXO] Owner ID: {owner_id or 'N/A'}")
                        print(f"[FLUXO] Setor: {sector}")
                        print(f"[FLUXO] Criando lead...")
                        
                        lead_id = crm.create_lead_salesforce(lead_data_prepared, owner_id=owner_id, sector=sector, summary=summary_comentario)
                        if lead_id:
                            salesforce_leads_by_contact[contact_id] = {
                                "id": lead_id,
                                "link": _build_sf_lead_link(lead_id)
                            }
                            safe_print(f"[FLUXO] [OK][OK][OK] LEAD CRIADO NO SALESFORCE [OK][OK][OK]")
                            print(f"[FLUXO]    Lead ID: {lead_id}")
                            print(f"[FLUXO]    Link: {_build_sf_lead_link(lead_id)}")
                            safe_print(f"[FLUXO]    Resumo adicionado no campo Coment_rio__c: [OK]")
                        else:
                            safe_print(f"[FLUXO] [ERRO] ERRO: Lead NÃO foi criado no Salesforce (retornou None)")
                    except Exception as e:
                        safe_print(f"[FLUXO] [ERRO] ERRO ao criar lead no Salesforce: {e}")
                        import traceback
                        traceback.print_exc()
                else:
                    # Lead já existe em cache (criado nesta sessão)
                    existing_lead = salesforce_leads_by_contact[contact_id]
                    existing_lead_id = existing_lead.get('id')
                    print(f"[FLUXO] [INFO] Lead já existe no Salesforce (criado nesta sessão)")
                    print(f"[FLUXO]    Lead ID: {existing_lead_id}")
                    print(f"[FLUXO]    Link: {existing_lead.get('link', 'N/A')}")
                    
                    # Atualiza o resumo no lead existente
                    if existing_lead_id:
                        try:
                            summary_text = _summarize_data({"Setor": sector, **lead_data})
                            summary_comentario = f"Resumo da conversa via WhatsApp:\n\n{summary_text}"
                            current_comment = crm.get_lead_comment(existing_lead_id)
                            if not current_comment:
                                print(f"[FLUXO] [INFO] Lead em cache sem comentário. Gravando resumo inicial...")
                                crm.ensure_lead_comment(existing_lead_id, summary_comentario)
                                safe_print(f"[FLUXO] [OK] Resumo inicial gravado no lead em cache (Coment_rio__c)")
                            else:
                                print(f"[FLUXO] [INFO] Lead em cache já possui comentário. Mantendo sem sobrescrever.")
                        except Exception as e:
                            print(f"[FLUXO] [AVISO] Erro ao atualizar resumo no lead existente: {e}")
            print(f"[FLUXO] {'-'*80}\n")
            
            # 2.3. Tenta agendar (só se dados completos e cliente não disser explicitamente que não quer)
            print(f"[FLUXO] [AGENDAMENTO] ETAPA 2.3: VERIFICANDO AGENDAMENTO")
            print(f"[FLUXO] {'-'*80}")
            cliente_nao_quer_reuniao = actions.get("no_meeting_wanted", False)
            reuniao_urgente = actions.get("urgent_meeting", False)
            cliente_confirmou = actions.get("confirmed_scheduling", False)
            needs_scheduling = actions.get("needs_scheduling", False)
            needs_reschedule = actions.get("needs_reschedule", False)  # Cliente disse que não pode o horário
            
            # VERIFICA SE JÁ FOI AGENDADO RECENTEMENTE
            ja_foi_agendado = False
            if conversation_history.get(contact_id):
                # Verifica as últimas 10 mensagens do assistente para ver se já agendou
                for msg in reversed(conversation_history[contact_id][-10:]):
                    if msg.get("role") == "assistant":
                        content = msg.get("content", "").lower()
                        # Verifica se há confirmação de agendamento nas mensagens anteriores
                        if any(phrase in content for phrase in [
                            "agendei pra", "agendei a reunião", "agendei para", 
                            "perfeito! agendei", "reunião agendada", "convite enviado",
                            "link do evento", "link:", "google.com/calendar/event"
                        ]):
                            ja_foi_agendado = True
                            print(f"[FLUXO] [AVISO] JÁ FOI AGENDADO - Detectado nas mensagens anteriores")
                            print(f"[FLUXO] [AVISO] Mensagem que confirma agendamento: {content[:100]}...")
                            break
            
            # Se já foi agendado, permite reagendamento se o cliente pedir
            if ja_foi_agendado:
                # Se o cliente pediu para trocar de horário, permite reagendamento
                if needs_reschedule:
                    print(f"[FLUXO] [REAGENDAR] Cliente quer trocar de horário - permitindo reagendamento")
                    needs_scheduling = True  # Permite buscar novos horários
                    cliente_confirmou = False  # Reseta confirmação para buscar novos slots
                else:
                    needs_scheduling = False
                    cliente_confirmou = False
                    print(f"[FLUXO] [PROTEÇÃO] Agendamento já foi feito - NÃO vai oferecer novos horários")
                
                # Adiciona mensagem de sistema informando que já foi agendado
                if conversation_history.get(contact_id):
                    try:
                        # Remove mensagem anterior sobre agendamento se existir
                        conversation_history[contact_id] = [
                            m for m in conversation_history[contact_id]
                            if not (
                                isinstance(m, dict)
                                and m.get("role") == "system"
                                and "AGENDAMENTO JÁ REALIZADO" in str(m.get("content", ""))
                            )
                        ]
                        # Adiciona mensagem do sistema informando que já foi agendado
                        if needs_reschedule:
                            agendamento_msg = {
                                "role": "system",
                                "content": "AGENDAMENTO JÁ REALIZADO - REAGENDAMENTO: O cliente já agendou uma reunião mas quer trocar de horário. Você DEVE buscar novos horários e oferecer opções. Quando o cliente escolher um novo horário, você DEVE atualizar o evento existente no Google Calendar e notificar o consultor sobre a mudança."
                            }
                        else:
                            agendamento_msg = {
                                "role": "system",
                                "content": "AGENDAMENTO JÁ REALIZADO: O cliente já agendou uma reunião. NÃO ofereça reagendamento automaticamente. Apenas responda dúvidas ou pergunte se quer trocar de horário. Se o cliente pedir para trocar de horário, você DEVE buscar novos horários e oferecer opções. Se o cliente fizer perguntas técnicas muito específicas que você não encontrar nas fichas técnicas, diga que como SDR não tem essas informações específicas e que na reunião que já foi marcada o consultor pode responder melhor."
                            }
                        # Insere após o system prompt (índice 0) e antes das mensagens do usuário
                        if len(conversation_history[contact_id]) > 0:
                            conversation_history[contact_id].insert(1, agendamento_msg)
                        else:
                            conversation_history[contact_id].append(agendamento_msg)
                    except Exception as e:
                        print(f"[FLUXO] [ERRO] Erro ao adicionar mensagem de agendamento: {e}")
            
            print(f"[FLUXO] [DEBUG] Ações detectadas:")
            print(f"[FLUXO]    - needs_scheduling: {needs_scheduling}")
            print(f"[FLUXO]    - cliente_confirmou: {cliente_confirmou}")
            print(f"[FLUXO]    - cliente_nao_quer_reuniao: {cliente_nao_quer_reuniao}")
            print(f"[FLUXO]    - reuniao_urgente: {reuniao_urgente}")
            print(f"[FLUXO]    - ja_foi_agendado: {ja_foi_agendado}")
            print(f"[FLUXO]    - scheduling_info: {actions.get('scheduling_info', {})}")
            print(f"[FLUXO]    - dados_completos: {dados_completos}")
            
            # Variáveis para armazenar resultado do agendamento (acessíveis fora do try)
            scheduling_success = False
            created_event = None
            start_dt_scheduled = None
            event_summary_text = ""
            resposta_gerada_automaticamente = False  # Flag para indicar que resposta já foi gerada
            assistant_reply_automatico = None  # Resposta gerada automaticamente
            
            # Se cliente disse que não pode o horário, busca novas opções
            if needs_reschedule:
                print(f"[FLUXO] [REAGENDAR] Cliente disse que não pode o horário - buscando novas opções...")
                # Não tenta agendar, apenas busca novos horários para oferecer
                should_try_schedule = False
            
            if reuniao_urgente:
                safe_print(f"[FLUXO] [AVISO] Reunião URGENTE detectada - NÃO vai agendar, apenas notificar consultor")
                # Atualiza resposta com linguagem factual (sem prometer ações fora do sistema)
                seller = seller_by_contact.get(contact_id) or {}
                seller_name = seller.get("name", "nosso consultor")
                assistant_reply = (
                    f"Entendi a urgência. Já registrei seu atendimento prioritário com o {seller_name}. "
                    "A equipe comercial segue o contato por aqui."
                )
                response_automation = {"add_to_denylist": True, "reason": "urgent_handoff"}
                # Atualiza histórico
                if conversation_history.get(contact_id):
                    last_msg = conversation_history[contact_id][-1]
                    if last_msg.get("role") == "assistant":
                        last_msg["content"] = assistant_reply
                # Não agenda, apenas notifica consultor (será feito na etapa 2.4)
            elif cliente_nao_quer_reuniao:
                safe_print(f"[FLUXO] [AVISO] Cliente disse que NÃO quer reunião - pulando agendamento")
            elif not cliente_confirmou:
                safe_print(f"[FLUXO] [AVISO] Cliente ainda NÃO confirmou o horário")
            
            # Se cliente confirmou OU tem dados básicos, SEMPRE busca slots
            # Para setor "cidades": nome + email + cidade (sem empresa)
            # Para outros setores: nome + email + empresa
            sector_low = (sector or "").lower()
            dados_basicos = _has_basic_scheduling_data(lead_data, sector_low)
            
            print(f"[FLUXO] [DEBUG] dados_basicos: {dados_basicos}")
            print(f"[FLUXO] [DEBUG]   - nome: {lead_data.get('nome')}")
            print(f"[FLUXO] [DEBUG]   - email: {lead_data.get('email')}")
            print(f"[FLUXO] [DEBUG]   - cidade: {lead_data.get('cidade')}")
            print(f"[FLUXO] [DEBUG]   - empresa: {lead_data.get('empresa')}")
            print(f"[FLUXO] [DEBUG]   - setor: {sector_low}")
            print(f"[FLUXO] [DEBUG] cliente_confirmou: {cliente_confirmou}")
            
            seller = seller_by_contact.get(contact_id) or {}
            print(f"[FLUXO] [DEBUG] seller: {seller}, tem email: {seller.get('email') if seller else False}")
            
            # Se cliente confirmou ("ok"), SEMPRE busca slots (mesmo sem dados completos - pode pedir email depois)
            # Se tem dados básicos, também busca slots
            if seller and seller.get("email") and (cliente_confirmou or dados_basicos or (needs_reschedule and ja_foi_agendado)):
                # Verifica se a última resposta da Íris já tem horário sugerido
                last_assistant_msg = None
                if conversation_history.get(contact_id):
                    for msg in reversed(conversation_history[contact_id]):
                        if msg.get("role") == "assistant":
                            last_assistant_msg = msg.get("content", "")
                            break
                
                # Verifica se já tem horário sugerido na resposta
                ja_tem_horario = last_assistant_msg and any(word in last_assistant_msg.lower() for word in ["às", "horas", "hora", "10h", "11h", "12h", "13h", "14h", "15h", "16h", "17h", "18h", "9h", "8h", "que tal", "funciona pra você", "te serve"])
                
                # Verifica se cliente mencionou período (ex: "amanhã pela tarde") na mensagem atual
                cliente_mentiou_periodo = any(phrase in user_text.lower() for phrase in ["amanhã", "amanha", "pela tarde", "pela manhã", "pela manha", "segunda", "terça", "quarta", "quinta", "sexta"])
                
                # Se cliente disse que não pode o horário, busca novas opções
                if needs_reschedule:
                    print(f"[FLUXO] [REAGENDAR] Cliente disse que não pode o horário - buscando novas opções...")
                    ja_tem_horario = False  # Força busca de novos horários
                
                # Se cliente confirmou ("ok") mas não há sessão de agendamento, inicia o processo
                if cliente_confirmou and not scheduling_sessions.get(contact_id):
                    print(f"[FLUXO] [INICIAR] Cliente confirmou mas não há sessão - iniciando agendamento...")
                    try:
                        # Inicia sessão de agendamento
                        sector = lead_data_by_contact.get(contact_id, {}).get("sector")
                        if not sector:
                            # Tenta detectar setor do lead_data
                            lead_data_raw = lead_data_by_contact.get(contact_id, {})
                            if isinstance(lead_data_raw, dict) and "sector" in lead_data_raw:
                                sector = lead_data_raw.get("sector")
                            elif isinstance(lead_data_raw, dict) and "data" in lead_data_raw:
                                # Tenta detectar do histórico
                                sector = _detect_sector(user_text)
                        
                        if sector:
                            _start_scheduling(contact_id, sector)
                            print(f"[FLUXO] [OK] Sessão de agendamento iniciada para setor {sector}")
                    except Exception as e:
                        print(f"[FLUXO] [ERRO] Erro ao iniciar sessão de agendamento: {e}")
                        import traceback
                        traceback.print_exc()
                
                # Se cliente confirmou ("ok") OU tem dados básicos (nome, email, empresa), SEMPRE busca slots (pode coletar resto depois)
                # Se cliente confirmou ("ok"), SEMPRE busca slots (prioridade máxima - mesmo sem dados completos)
                # Se tem dados básicos OU NÃO tem horário sugerido OU cliente mencionou período OU cliente disse que não pode, busca slots automaticamente e atualiza resposta
                should_search_slots = (
                    cliente_confirmou
                    or dados_basicos
                    or not ja_tem_horario
                    or cliente_mentiou_periodo
                    or needs_reschedule
                    or ja_foi_agendado
                )
                print(f"[FLUXO] [DEBUG] should_search_slots: {should_search_slots}")
                print(f"[FLUXO] [DEBUG]   - cliente_confirmou: {cliente_confirmou}")
                print(f"[FLUXO] [DEBUG]   - ja_tem_horario: {ja_tem_horario}")
                print(f"[FLUXO] [DEBUG]   - cliente_mentiou_periodo: {cliente_mentiou_periodo}")
                print(f"[FLUXO] [DEBUG]   - needs_reschedule: {needs_reschedule}")
                
                if should_search_slots:
                        print(f"[FLUXO] [BUSCA] Buscando slots automaticamente...")
                        try:
                            cal_id = seller.get("calendarId") or seller.get("calendar_id") or "primary"
                            impersonate_email = seller.get("email")
                            tzinfo = _get_tzinfo("America/Sao_Paulo")
                            now = datetime.now(tzinfo)
                            # Garante que start_from seja sempre no futuro (pelo menos 1 hora a partir de agora)
                            min_start = now + timedelta(hours=1)
                            
                            # Tenta extrair período/dia da mensagem do cliente (ex: "quinta de manhã")
                            user_msg_lower = user_text.lower()
                            start_from = None
                            max_days_ahead = 3
                            
                            import re
                            is_afternoon = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+tarde\b", user_msg_lower) is not None
                            is_morning = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+(manhã|manha)\b", user_msg_lower) is not None
                            preferred_time = time(14, 0) if is_afternoon else (time(9, 0) if is_morning else time(9, 0))

                            weekday_map = {
                                "segunda": 0,
                                "terça": 1,
                                "terca": 1,
                                "quarta": 2,
                                "quinta": 3,
                                "sexta": 4,
                                "sábado": 5,
                                "sabado": 5,
                                "domingo": 6,
                            }
                            weekday_match = re.search(r"\b(segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b", user_msg_lower)

                            if "amanhã" in user_msg_lower or "amanha" in user_msg_lower:
                                target = now + timedelta(days=1)
                                start_from = datetime.combine(target.date(), preferred_time, tzinfo)
                                # Garante que seja no futuro
                                if start_from <= now:
                                    start_from = min_start
                            elif weekday_match:
                                target_wd = weekday_map.get(weekday_match.group(1))
                                if target_wd is None:
                                    target = now + timedelta(days=1)
                                else:
                                    days_ahead = (target_wd - now.weekday()) % 7
                                    if days_ahead == 0 and now.time() >= preferred_time:
                                        days_ahead = 7
                                    target = now + timedelta(days=days_ahead)
                                    if days_ahead > max_days_ahead:
                                        max_days_ahead = 14
                                start_from = datetime.combine(target.date(), preferred_time, tzinfo)
                                # Garante que seja no futuro
                                if start_from <= now:
                                    start_from = min_start
                            else:
                                if needs_reschedule:
                                    last_dt = None
                                    if conversation_history.get(contact_id):
                                        for msg in reversed(conversation_history[contact_id]):
                                            if msg.get("role") != "assistant":
                                                continue
                                            iris_msg = msg.get("content", "")
                                            m = re.search(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\s+às\s+(\d{1,2}):(\d{2})\b", iris_msg)
                                            if not m:
                                                continue
                                            day = int(m.group(1))
                                            month = int(m.group(2))
                                            year_raw = m.group(3)
                                            hour = int(m.group(4))
                                            minute = int(m.group(5))
                                            if year_raw:
                                                year = int(year_raw) if len(year_raw) == 4 else (2000 + int(year_raw))
                                            else:
                                                year = now.year
                                            try:
                                                last_dt = datetime(year, month, day, hour, minute, tzinfo=tzinfo)
                                            except Exception:
                                                last_dt = None
                                            break
                                    if last_dt and last_dt > now:
                                        start_from = last_dt + timedelta(minutes=60)
                                    else:
                                        target = now + timedelta(days=1)
                                        start_from = datetime.combine(target.date(), preferred_time, tzinfo)
                                        # Garante que seja no futuro
                                        if start_from <= now:
                                            start_from = min_start
                                else:
                                    target = now + timedelta(days=1)
                                    start_from = datetime.combine(target.date(), preferred_time, tzinfo)
                                    # Garante que seja no futuro (pelo menos 1 hora a partir de agora)
                                    if start_from <= now:
                                        start_from = min_start
                            
                            # Garante que start_from seja sempre no futuro
                            if start_from is None or start_from <= now:
                                start_from = min_start
                            
                            print(f"[FLUXO] [CALENDAR] Buscando 3 slots a partir de: {start_from.strftime('%d/%m/%Y %H:%M')}")
                            print(f"[FLUXO] [CALENDAR] Calendar ID: {cal_id}")
                            print(f"[FLUXO] [CALENDAR] Impersonate Email: {impersonate_email}")
                            
                            # Busca 3 slots disponíveis
                            slots = gcal_scheduler.find_next_slots(
                                calendar_id=cal_id,
                                start_from=start_from,
                                count=12,
                                duration_minutes=30,
                                work_start=time(8, 0),
                                work_end=time(17, 30),
                                lunch_start=time(12, 0),
                                lunch_end=time(13, 0),
                                max_days_ahead=max_days_ahead,
                                impersonate_email=impersonate_email,
                            )
                            
                            if slots:
                                # CRÍTICO: Filtra slots para garantir que todos sejam no futuro
                                filtered_slots_fluxo = []
                                for s in slots:
                                    if s["start"] >= min_start and s["start"].weekday() < 5:
                                        filtered_slots_fluxo.append(s)
                                
                                if filtered_slots_fluxo:
                                    slots = filtered_slots_fluxo
                                    selected = _enforce_slot_distribution(slots)
                                    if not _slots_match_distribution(selected):
                                        next_day = start_from.date() + timedelta(days=1)
                                        while next_day.weekday() >= 5:
                                            next_day = next_day + timedelta(days=1)
                                        start_from_2 = datetime.combine(next_day, time(8, 0), tzinfo)
                                        extra2 = gcal_scheduler.find_next_slots(
                                            calendar_id=cal_id,
                                            start_from=start_from_2,
                                            count=12,
                                            duration_minutes=30,
                                            work_start=time(8, 0),
                                            work_end=time(17, 30),
                                            lunch_start=time(12, 0),
                                            lunch_end=time(13, 0),
                                            max_days_ahead=max_days_ahead,
                                            impersonate_email=impersonate_email,
                                        )
                                        seen = {(s["start"].isoformat(), s["end"].isoformat()) for s in slots}
                                        for s in extra2:
                                            if s["start"] >= min_start and s["start"].weekday() < 5:
                                                key = (s["start"].isoformat(), s["end"].isoformat())
                                                if key not in seen:
                                                    slots.append(s)
                                                    seen.add(key)
                                                if len(slots) >= 24:
                                                    break
                                        selected = _enforce_slot_distribution(slots)
                                    slots = selected
                                    seller_name = seller.get("name", "nosso consultor")
                                    safe_print(f"[FLUXO] [OK] {len(slots)} slots encontrados (filtrados para futuro).")
                                else:
                                    slots = []
                                    safe_print(f"[FLUXO] [AVISO] Nenhum slot futuro encontrado após filtro.")
                            else:
                                slots = []
                                seller_name_empty = seller.get("name", "nosso consultor")

                                scheduling_sessions[contact_id] = {
                                    "stage": "await_confirm",
                                    "calendarId": cal_id,
                                    "timezone": "America/Sao_Paulo",
                                    "duration": 30,
                                    "workStart": "08:00",
                                    "workEnd": "17:30",
                                    "impersonateEmail": impersonate_email,
                                    "sector": sector,
                                    "proposed_slots": slots,
                                    "seller_name": seller_name_empty,
                                }

                                # CRÍTICO: Filtra slots novamente antes de formatar
                                tzinfo_final = _get_tzinfo("America/Sao_Paulo")
                                now_final = datetime.now(tzinfo_final)
                                min_start_final = now_final + timedelta(hours=1)
                                
                                slots_final_filtered = []
                                for s in slots[:3]:
                                    if s["start"] >= min_start_final and s["start"].weekday() < 5:
                                        slots_final_filtered.append(s)
                                
                                if not slots_final_filtered:
                                    # Se não há slots futuros, busca novamente
                                    print(f"[FLUXO] [AVISO] Nenhum slot futuro nos 3 primeiros, buscando mais...")
                                    extra_final = gcal_scheduler.find_next_slots(
                                        calendar_id=cal_id,
                                        start_from=min_start_final,
                                        count=6,
                                        duration_minutes=30,
                                        work_start=time(8, 0),
                                        work_end=time(17, 30),
                                        lunch_start=time(12, 0),
                                        lunch_end=time(13, 0),
                                        max_days_ahead=14,
                                        impersonate_email=impersonate_email,
                                    )
                                    for s in extra_final:
                                        if s["start"] >= min_start_final and s["start"].weekday() < 5:
                                            slots_final_filtered.append(s)
                                            if len(slots_final_filtered) >= 3:
                                                break
                                
                                if slots_final_filtered:
                                    slots = slots_final_filtered[:3]
                                    scheduling_sessions[contact_id]["proposed_slots"] = slots
                                    
                                    seller_name_final = seller.get("name", "nosso consultor")
                                    msg_parts = [f"Ótimo. Tenho estes horários livres com o {seller_name_final}:"]
                                    for i, s in enumerate(slots):
                                        d_name = ["Segunda", "Terça", "Quarta", "Quinta", "Sexta", "Sábado", "Domingo"][s["start"].weekday()]
                                        day_str = s["start"].strftime("%d/%m")
                                        time_str = s["start"].strftime("%H:%M")
                                        msg_parts.append(f"{i+1}. {d_name} ({day_str}) às {time_str}")
                                    msg_parts.append("Qual funciona pra você?")
                                    new_reply = "\n".join(msg_parts)
                                else:
                                    # Se ainda não há slots, oferece que o consultor vai chamar
                                    seller_name = seller.get("name", "nosso consultor")
                                    new_reply = (
                                        f"Entendi. Já registrei sua solicitação com o {seller_name}. "
                                        "A equipe comercial vai seguir por aqui para combinar o melhor horário."
                                    )
                                
                                # Atualiza a última resposta da Íris E também atualiza assistant_reply para ser retornada
                                if conversation_history.get(contact_id):
                                    for msg in reversed(conversation_history[contact_id]):
                                        if msg.get("role") == "assistant":
                                            msg["content"] = new_reply
                                            break
                                assistant_reply = new_reply  # Garante que a resposta atualizada seja retornada
                                assistant_reply_automatico = new_reply  # Armazena resposta automática
                                resposta_gerada_automaticamente = True  # Marca que resposta foi gerada
                                safe_print(f"[FLUXO] [OK] Resposta atualizada com sugestão de horário")
                                print(f"[FLUXO] [DEBUG] Aguardando confirmação do cliente para agendar...")
                        except Exception as e:
                            safe_print(f"[FLUXO] [ERRO] Erro ao buscar slots automaticamente: {e}")
                            import traceback
                            traceback.print_exc()
                else:
                    safe_print(f"[FLUXO] [OK] Íris já sugeriu horário - aguardando confirmação do cliente")
                    print(f"[FLUXO] [DEBUG] Última mensagem da Íris: {last_assistant_msg[:100] if last_assistant_msg else 'N/A'}...")
                print(f"[FLUXO] Aguardando confirmação do cliente...")
            
            # Tenta agendar se:
            # 1. Cliente confirmou horário, OU
            # 2. Dados completos E precisa agendar E cliente não disse que não quer, OU
            # 3. Dados completos E cliente mencionou período de agendamento (ex: "amanhã pela tarde")
            cliente_mentiou_periodo_agendamento = any(phrase in user_text.lower() for phrase in [
                "gostaria de uma reunião", "quero uma reunião", "preciso de uma reunião",
                "pode agendar", "agendar", "reunião amanhã", "reunião pela tarde",
                "reunião pela manhã", "reunião segunda", "reunião terça"
            ])
            
            # REGRA CRÍTICA: Só tenta agendar se:
            # 1. Cliente confirmou explicitamente um horário, OU
            # 2. Dados completos E já ofereceu 3 opções E cliente confirmou uma delas
            # NUNCA agenda sem oferecer 3 opções primeiro (exceto se cliente pediu horário específico)
            
            # Verifica se a Íris já ofereceu opções de horários na última mensagem
            iris_ja_ofereceu_opcoes = False
            iris_ja_sugeriu_horario = False
            if conversation_history.get(contact_id):
                for msg in reversed(conversation_history[contact_id]):
                    if msg.get("role") == "assistant":
                        iris_msg = msg.get("content", "").lower()
                        # Verifica se a mensagem contém "opções:" ou "opções de horários" ou lista de horários
                        if "opções:" in iris_msg or "opções de horários" in iris_msg or "opções" in iris_msg and ("às" in iris_msg or "h" in iris_msg):
                            iris_ja_ofereceu_opcoes = True
                            print(f"[FLUXO] [DEBUG] Íris já ofereceu opções de horários na última mensagem")
                        if ("posso marcar" in iris_msg or "posso agendar" in iris_msg or "confirmo" in iris_msg) and re.search(r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\s+às\s+\d{1,2}:\d{2}\b", iris_msg):
                            iris_ja_sugeriu_horario = True
                        break
            
            # Permite reagendamento se já foi agendado E cliente pediu para trocar
            is_rescheduling = ja_foi_agendado and needs_reschedule
            existing_sched = scheduling_sessions.get(contact_id) or {}
            entered_scheduling_funnel = bool(
                ja_foi_agendado
                or (existing_sched.get("stage") in ["await_confirm", "await_email"])
                or existing_sched.get("pending_slot")
                or existing_sched.get("proposed_slots")
                or iris_ja_ofereceu_opcoes
                or iris_ja_sugeriu_horario
            )
            
            should_try_schedule = (
                # Regra de proteção:
                # - antes de entrar no funil de agendamento, exige dados completos;
                # - depois que já entrou no funil, não bloqueia para evitar perder o cliente.
                (dados_completos or entered_scheduling_funnel)
                # E se a Íris JÁ TIVER oferecido opções (e o cliente confirmou)
                # Isso evita agendamento automático na primeira mensagem ("gostaria de agendar")
                and cliente_confirmou and (iris_ja_ofereceu_opcoes or iris_ja_sugeriu_horario)
                # E NÃO se já foi agendado (exceto se for reagendamento)
                and (not ja_foi_agendado or is_rescheduling)
            )
            
            # Se cliente disse que não pode o horário E já foi agendado, permite reagendamento
            if needs_reschedule and ja_foi_agendado:
                print(f"[FLUXO] [REAGENDAR] Cliente quer trocar de horário - permitindo reagendamento")
                # Mantém needs_scheduling para buscar novos slots
                needs_scheduling = True
                # Se já ofereceu opções e cliente confirmou, pode agendar novo horário
                if iris_ja_ofereceu_opcoes and cliente_confirmou:
                    should_try_schedule = True
            elif needs_reschedule:
                print(f"[FLUXO] [REAGENDAR] Cliente disse que não pode o horário - NÃO vai agendar, vai buscar novas opções")
                should_try_schedule = False
                # Força busca de novos slots para oferecer ao cliente
                needs_scheduling = True  # Mantém a flag para buscar novos horários
                cliente_confirmou = False  # Garante que não confirma automaticamente
            
            # Se dados completos mas ainda não ofereceu opções, NÃO agenda - apenas oferece opções
            if dados_completos and needs_scheduling and not cliente_nao_quer_reuniao and not reuniao_urgente and not iris_ja_ofereceu_opcoes:
                print(f"[FLUXO] [DEBUG] Dados completos mas ainda não ofereceu opções - vai oferecer 3 opções primeiro")
                should_try_schedule = False
            
            # Antes de entrar no funil de agenda, dados incompletos ainda bloqueiam.
            if not dados_completos and not entered_scheduling_funnel:
                print(f"[FLUXO] [BLOQUEIO] Dados incompletos fora do funil de agendamento - bloqueando avanço")
                print(f"[FLUXO] [BLOQUEIO] Perguntas faltando: {perguntas_faltando if 'perguntas_faltando' in locals() else 'N/A'}")
                should_try_schedule = False
            elif not dados_completos and entered_scheduling_funnel:
                print(f"[FLUXO] [OVERRIDE] Dados incompletos, mas contato já entrou no funil de agendamento")
                print(f"[FLUXO] [OVERRIDE] Não vou bloquear o agendamento para não perder o cliente")
            
            if should_try_schedule:
                print(f"[FLUXO] [AGENDAR] Tentando agendar reunião...")
                print(f"[FLUXO] [DEBUG] Motivo: cliente_confirmou={cliente_confirmou}, dados_completos={dados_completos}, needs_scheduling={needs_scheduling}, cliente_mentiou_periodo={cliente_mentiou_periodo_agendamento}")
            else:
                print(f"[FLUXO] [AGENDAR] NÃO vai agendar agora:")
                print(f"[FLUXO] [DEBUG]    - cliente_confirmou: {cliente_confirmou}")
                print(f"[FLUXO] [DEBUG]    - dados_completos: {dados_completos}")
                print(f"[FLUXO] [DEBUG]    - needs_scheduling: {needs_scheduling}")
                print(f"[FLUXO] [DEBUG]    - cliente_mentiou_periodo: {cliente_mentiou_periodo_agendamento}")
                print(f"[FLUXO] [DEBUG]    - cliente_nao_quer_reuniao: {cliente_nao_quer_reuniao}")
                print(f"[FLUXO] [DEBUG]    - reuniao_urgente: {reuniao_urgente}")

            scheduling_info = actions.get("scheduling_info", {})
            
            try:
                if not should_try_schedule:
                    # GATILHO DE PROTEÇÃO: Pula o bloco de agendamento se não deve agendar
                    # Isso evita ter que reindentar 500 linhas de código
                    raise ValueError("SKIP_SCHEDULING_PROTECTION")

                seller = seller_by_contact.get(contact_id) or {}
                print(f"[FLUXO] [AGENDAR] Verificando vendedor...")
                print(f"[FLUXO] [DEBUG] Seller encontrado: {seller.get('name', 'N/A')}")
                print(f"[FLUXO] [DEBUG] Seller email: {seller.get('email', 'N/A')}")
                
                # Valida se o email não é fake/default
                seller_email = seller.get("email", "")
                is_fake_email = (
                    not seller_email or 
                    seller_email == "vendedor.default@exemplo.com" or
                    "@exemplo.com" in seller_email.lower() or
                    seller.get('name', '') == "Vendedor Default"
                )
                
                if is_fake_email:
                    safe_print(f"[FLUXO] [ERRO] [ERRO] Vendedor com email inválido/fake detectado!")
                    safe_print(f"[FLUXO] [ERRO]    - Nome: {seller.get('name', 'N/A')}")
                    safe_print(f"[FLUXO] [ERRO]    - Email: {seller_email}")
                    safe_print(f"[FLUXO] [ERRO]    - Tentando re-rotear vendedor...")
                    
                    # Tenta re-rotear
                    lead_record = lead_data_by_contact.get(contact_id, {}) or {}
                    lead_data = (lead_record.get("data") if isinstance(lead_record, dict) and "data" in lead_record else lead_record) or {}
                    sector = (lead_record.get("sector") if isinstance(lead_record, dict) else None) or lead_data.get("setor")
                    if sector:
                        ddd = _extract_ddd(contact_id)
                        estado = lead_data.get("estado") or lead_data.get("state") or lead_data.get("uf")
                        safe_print(f"[FLUXO] [ERRO] Re-roteando com: DDD={ddd}, Estado={estado}, Setor={sector}")
                        seller = _route_seller(ddd, estado, sector)
                        seller_by_contact[contact_id] = seller
                        seller_email = seller.get("email", "")
                        safe_print(f"[FLUXO] [ERRO] Novo vendedor: {seller.get('name', 'N/A')}, Email: {seller_email}")
                
                if seller and seller_email and not is_fake_email:
                    cal_id = seller.get("calendarId") or seller.get("calendar_id") or "primary"
                    impersonate_email = seller.get("email")
                    
                    # Busca próximo slot disponível
                    tzinfo = _get_tzinfo("America/Sao_Paulo")
                    now = datetime.now(tzinfo)
                    
                    # PRIMEIRO: Tenta extrair horário da mensagem do CLIENTE (quando ele pede remarcação ou sugere horário)
                    # Se o cliente pediu um horário específico (ex: "poderia ser às 9:00"), usa esse horário
                    start_dt = None
                    cliente_sugeriu_horario_especifico = False
                    horario_sugerido_original = None
                    horario_da_iris = None
                    horario_do_cliente = None
                    
                    # Extrai horário da mensagem do CLIENTE primeiro (última mensagem do usuário)
                    import re
                    user_message_lower = user_text.lower()
                    # Procura por padrões como "9:00", "09:00", "9h", "às 9:00", "poderia ser às 9:00", "pode ser as 9:00"
                    # IMPORTANTE: Procura primeiro por padrões mais específicos que indicam que o cliente está PEDINDO um horário
                    cliente_hora_patterns = [
                        r'(?:poderia|pode|poderia ser|pode ser)\s+(?:ser\s+)?(?:às|as)\s+(\d{1,2}):?(\d{2})?',  # "poderia ser às 9:00", "pode ser as 9"
                        r'(\d{1,2}):(\d{2})',  # "9:00", "09:00"
                        r'às\s+(\d{1,2}):?(\d{2})?',  # "às 9:00", "às 9"
                        r'(\d{1,2})\s*h',  # "9h", "9 h"
                    ]
                    
                    for pattern in cliente_hora_patterns:
                        match = re.search(pattern, user_message_lower)
                        if match:
                            if ':' in pattern:
                                hour = int(match.group(1))
                                minute = int(match.group(2)) if len(match.groups()) > 1 and match.group(2) else 0
                            else:
                                hour = int(match.group(1))
                                minute = 0
                            
                            # Tenta extrair data também
                            date_match = re.search(r'(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?', user_message_lower)
                            if date_match:
                                day = int(date_match.group(1))
                                month = int(date_match.group(2))
                                year_str = date_match.group(3)
                                if year_str:
                                    year = int(year_str) if len(year_str) == 4 else (2000 + int(year_str))
                                else:
                                    # Assume mesma data que a Íris sugeriu ou amanhã
                                    tomorrow = now + timedelta(days=1)
                                    year = tomorrow.year
                                
                                try:
                                    horario_do_cliente = datetime(year, month, day, hour, minute, tzinfo=tzinfo)
                                    safe_print(f"[FLUXO] [OK] Horário extraído da mensagem do CLIENTE: {horario_do_cliente.strftime('%d/%m/%Y %H:%M')}")
                                    break
                                except:
                                    pass
                            else:
                                # Se não tem data, assume mesma data que a Íris sugeriu ou amanhã
                                # Tenta pegar data da última mensagem da Íris
                                if conversation_history.get(contact_id):
                                    for msg in reversed(conversation_history[contact_id]):
                                        if msg.get("role") == "assistant":
                                            iris_msg = msg.get("content", "")
                                            date_match_iris = re.search(r'(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?', iris_msg)
                                            if date_match_iris:
                                                day = int(date_match_iris.group(1))
                                                month = int(date_match_iris.group(2))
                                                year_str = date_match_iris.group(3)
                                                if year_str:
                                                    year = int(year_str) if len(year_str) == 4 else (2000 + int(year_str))
                                                else:
                                                    tomorrow = now + timedelta(days=1)
                                                    year = tomorrow.year
                                                
                                                try:
                                                    horario_do_cliente = datetime(year, month, day, hour, minute, tzinfo=tzinfo)
                                                    safe_print(f"[FLUXO] [OK] Horário extraído da mensagem do CLIENTE (com data da Íris): {horario_do_cliente.strftime('%d/%m/%Y %H:%M')}")
                                                    break
                                                except:
                                                    pass
                                            break
                                
                                # Se não encontrou data, assume amanhã
                                if not horario_do_cliente:
                                    tomorrow = now + timedelta(days=1)
                                    try:
                                        horario_do_cliente = datetime.combine(tomorrow.date(), time(hour, minute), tzinfo)
                                        safe_print(f"[FLUXO] [OK] Horário extraído da mensagem do CLIENTE (assumindo amanhã): {horario_do_cliente.strftime('%d/%m/%Y %H:%M')}")
                                    except:
                                        pass
                            
                            if horario_do_cliente:
                                break
                    
                    # PRIORIDADE 1: Se encontrou horário do cliente, usa ele (cliente pediu horário específico)
                    if horario_do_cliente:
                        start_dt = horario_do_cliente
                        cliente_sugeriu_horario_especifico = True
                        horario_sugerido_original = horario_do_cliente
                        safe_print(f"[FLUXO] [OK] PRIORIDADE: Usando horário que o CLIENTE pediu: {horario_do_cliente.strftime('%d/%m/%Y %H:%M')}")
                    
                    # PRIORIDADE 2: Se não encontrou horário do cliente, tenta extrair da última mensagem da Íris (quando ela sugeriu)
                    # Isso é importante porque quando o cliente confirma "pode ser sim", 
                    # ele está confirmando o horário que a Íris sugeriu, não um novo horário
                    # MAS só se o cliente NÃO pediu um horário específico antes
                    if not start_dt and conversation_history.get(contact_id):
                        for msg in reversed(conversation_history[contact_id]):
                            if msg.get("role") == "assistant":
                                iris_msg = msg.get("content", "")
                                # Procura por padrões como "05/12/2025 às 10:00" ou "às 10:00" ou "10:00"
                                import re
                                # Padrão: DD/MM/YYYY às HH:MM ou DD/MM às HH:MM (com "às" ou "as")
                                date_time_pattern = r'(\d{1,2})[/-](\d{1,2})(?:[/-](\d{2,4}))?\s*(?:às|as)\s*(\d{1,2}):?(\d{2})?'
                                match = re.search(date_time_pattern, iris_msg)
                                if match:
                                    day = int(match.group(1))
                                    month = int(match.group(2))
                                    year_str = match.group(3)
                                    hour = int(match.group(4))
                                    minute = int(match.group(5)) if match.group(5) else 0
                                    
                                    # Determina o ano
                                    if year_str:
                                        if len(year_str) == 2:
                                            year = 2000 + int(year_str)
                                        else:
                                            year = int(year_str)
                                    else:
                                        # Se não tem ano, assume amanhã ou hoje
                                        target_date = now + timedelta(days=1)
                                        year = target_date.year
                                    
                                    try:
                                        horario_da_iris = datetime(year, month, day, hour, minute, tzinfo=tzinfo)
                                        safe_print(f"[FLUXO] [OK] Horário extraído da mensagem da Íris: {horario_da_iris.strftime('%d/%m/%Y %H:%M')}")
                                        break
                                    except:
                                        pass
                                
                                # Se não encontrou com padrão completo, tenta apenas hora (ex: "às 10:00")
                                if not horario_da_iris:
                                    hour_pattern = r'às\s+(\d{1,2}):?(\d{2})?'
                                    hour_match = re.search(hour_pattern, iris_msg)
                                    if hour_match:
                                        hour = int(hour_match.group(1))
                                        minute = int(hour_match.group(2)) if hour_match.group(2) else 0
                                        # Assume amanhã se não tem data
                                        target_date = now + timedelta(days=1)
                                        try:
                                            horario_da_iris = datetime.combine(target_date.date(), time(hour, minute), tzinfo)
                                            safe_print(f"[FLUXO] [OK] Horário extraído da mensagem da Íris (apenas hora): {horario_da_iris.strftime('%d/%m/%Y %H:%M')}")
                                            break
                                        except:
                                            pass
                                
                                # Se encontrou horário da Íris, para de procurar
                                if horario_da_iris:
                                    break
                    
                    # Se encontrou horário da Íris, usa ele (cliente confirmou esse horário)
                    # MAS só se não encontrou horário do cliente primeiro
                    if horario_da_iris and not horario_do_cliente:
                        start_dt = horario_da_iris
                        cliente_sugeriu_horario_especifico = False  # Cliente confirmou horário da Íris, não sugeriu novo
                        horario_sugerido_original = horario_da_iris
                        safe_print(f"[FLUXO] [OK] Usando horário que a Íris sugeriu e o cliente confirmou: {horario_da_iris.strftime('%d/%m/%Y %H:%M')}")
                        # Se cliente já confirmou (disse "ok", "sim", etc), marca como não sugeriu horário específico
                        # para que o código agende direto sem perguntar novamente
                        if cliente_confirmou:
                            cliente_sugeriu_horario_especifico = False
                    elif horario_do_cliente:
                        # Cliente pediu horário específico - prioriza esse
                        start_dt = horario_do_cliente
                        cliente_sugeriu_horario_especifico = True
                        horario_sugerido_original = horario_do_cliente
                        safe_print(f"[FLUXO] [OK] Usando horário que o CLIENTE pediu: {horario_do_cliente.strftime('%d/%m/%Y %H:%M')}")
                    
                    # Se não encontrou horário da Íris, tenta usar data/hora do scheduling_info (cliente sugeriu novo horário)
                    if not start_dt and scheduling_info.get("date") and scheduling_info.get("time"):
                        try:
                            # Melhora o parsing: extrai hora específica (ex: "16h" -> 16)
                            time_str = scheduling_info.get("time", "").lower()
                            hora_extraida = None
                            
                            # Tenta extrair hora de padrões como "16h", "16:00", "16", "9:00", "09:00"
                            import re
                            # Primeiro tenta formato completo "HH:MM" ou "H:MM"
                            hora_minuto_match = re.search(r'(\d{1,2}):(\d{2})', time_str)
                            if hora_minuto_match:
                                hora_extraida = int(hora_minuto_match.group(1))
                                minuto_extraido = int(hora_minuto_match.group(2))
                            else:
                                # Se não encontrou formato completo, tenta apenas hora
                                hora_match = re.search(r'(\d{1,2})[h:]?', time_str)
                                if hora_match:
                                    hora_extraida = int(hora_match.group(1))
                                    minuto_extraido = 0
                                else:
                                    hora_extraida = None
                                    minuto_extraido = 0
                            
                            # Parse da data
                            date_str = scheduling_info.get("date", "").lower()
                            if "amanhã" in date_str or "amanha" in date_str:
                                target_date = now + timedelta(days=1)
                            elif "hoje" in date_str:
                                target_date = now
                            else:
                                from dateutil import parser as dateparser
                                try:
                                    # Tenta parsear com locale pt_BR
                                    target_date = dateparser.parse(date_str, settings={'TIMEZONE': 'America/Sao_Paulo', 'PREFER_DATES_FROM': 'future'})
                                except TypeError:
                                    # Se não suportar settings, tenta sem
                                    target_date = dateparser.parse(date_str)
                                if target_date and target_date.tzinfo is None:
                                    target_date = target_date.replace(tzinfo=tzinfo)
                            
                            if target_date and hora_extraida is not None:
                                # Usa o horário específico sugerido pelo cliente (com minutos se disponível)
                                start_dt = datetime.combine(target_date.date(), time(hora_extraida, minuto_extraido), tzinfo)
                                cliente_sugeriu_horario_especifico = True
                                horario_sugerido_original = start_dt
                                safe_print(f"[FLUXO] [OK] Horário específico do cliente: {start_dt.strftime('%d/%m/%Y %H:%M')}")
                            else:
                                # Fallback: tenta parsear com dateparser
                                from dateutil import parser as dateparser
                                combined = f"{scheduling_info['date']} {scheduling_info['time']}"
                                try:
                                    start_dt = dateparser.parse(combined, settings={'TIMEZONE': 'America/Sao_Paulo', 'PREFER_DATES_FROM': 'future'})
                                except TypeError:
                                    start_dt = dateparser.parse(combined)
                                if start_dt and start_dt.tzinfo is None:
                                    start_dt = start_dt.replace(tzinfo=tzinfo)
                        except Exception as e:
                            safe_print(f"[FLUXO] [AVISO] Erro ao parsear horário sugerido: {e}")
                            pass
                    
                    if not start_dt:
                        tomorrow = now + timedelta(days=1)
                        start_dt = datetime.combine(tomorrow.date(), time(14, 0), tzinfo)
                    
                    # Se cliente sugeriu horário específico, verifica disponibilidade PRIMEIRO
                    if cliente_sugeriu_horario_especifico and horario_sugerido_original:
                        end_dt_sugerido = horario_sugerido_original + timedelta(minutes=30)
                        is_available = gcal_scheduler.is_free(
                            cal_id,
                            horario_sugerido_original,
                            end_dt_sugerido,
                            impersonate_email=impersonate_email
                        )
                        
                        if is_available:
                            # Horário sugerido está disponível - usa ele!
                            safe_print(f"[FLUXO] [OK] Horário sugerido pelo cliente está DISPONÍVEL: {horario_sugerido_original.strftime('%d/%m/%Y %H:%M')}")
                            start_dt = horario_sugerido_original
                            end_dt = end_dt_sugerido
                            slot = {"start": start_dt, "end": end_dt}
                        else:
                            # Horário não disponível - NÃO agenda automaticamente, precisa perguntar ao cliente primeiro
                            safe_print(f"[FLUXO] [AVISO] Horário sugerido ({horario_sugerido_original.strftime('%H:%M')}) NÃO está disponível")
                            safe_print(f"[FLUXO] [AVISO] Buscando próximo horário disponível para SUGERIR ao cliente...")
                            slot_alternativo = gcal_scheduler.find_next_slot(
                                calendar_id=cal_id,
                                start_from=horario_sugerido_original,
                                duration_minutes=30,
                                work_start=time(8, 0),
                                work_end=time(17, 30),
                                lunch_start=time(12, 0),
                                lunch_end=time(13, 0),
                                impersonate_email=impersonate_email
                            )
                            if slot_alternativo:
                                horario_alternativo = slot_alternativo["start"]
                                safe_print(f"[FLUXO] [AVISO] Próximo horário disponível: {horario_alternativo.strftime('%d/%m/%Y %H:%M')}")
                                # NÃO agenda ainda - precisa perguntar ao cliente primeiro
                                # Atualiza a resposta do assistente para perguntar ao cliente
                                seller_name = seller.get("name", "nosso consultor")
                                horario_original_txt = horario_sugerido_original.strftime('%H:%M')
                                horario_alt_txt = horario_alternativo.strftime('%d/%m/%Y às %H:%M')
                                assistant_reply = f"Esse horário ({horario_original_txt}) não está disponível para o {seller_name}. Que tal remarcar a reunião para {horario_alt_txt}? Funciona pra você?"
                                # Atualiza histórico
                                if conversation_history.get(contact_id):
                                    last_msg = conversation_history[contact_id][-1]
                                    if last_msg.get("role") == "assistant":
                                        last_msg["content"] = assistant_reply
                                # NÃO agenda ainda - aguarda confirmação do cliente
                                slot = None
                                scheduling_success = False
                                created_event = None
                                start_dt_scheduled = None
                            else:
                                safe_print(f"[FLUXO] [AVISO] Nenhum slot disponível encontrado")
                                slot = None
                                scheduling_success = False
                                created_event = None
                                start_dt_scheduled = None
                        
                        # Se o cliente sugeriu horário específico e está disponível, PERGUNTA primeiro antes de agendar
                        # MAS se o cliente já confirmou (disse "ok", "sim", etc), agenda direto
                        if slot and cliente_sugeriu_horario_especifico and not cliente_confirmou:
                            # Cliente pediu horário específico e está disponível - PERGUNTA antes de agendar (só se ainda não confirmou)
                            seller_name = seller.get("name", "nosso consultor")
                            when_txt = start_dt.strftime('%d/%m/%Y às %H:%M')
                            confirmation_msg = f"Perfeito! Esse horário está livre. Confirmo a reunião com o {seller_name} para {when_txt}? Funciona pra você?"
                            
                            assistant_reply = confirmation_msg
                            
                            # Atualiza histórico
                            if conversation_history.get(contact_id):
                                last_msg = conversation_history[contact_id][-1]
                                if last_msg.get("role") == "assistant":
                                    last_msg["content"] = confirmation_msg
                            
                            # NÃO agenda ainda - aguarda confirmação do cliente
                            slot = None
                            scheduling_success = False
                            created_event = None
                            start_dt_scheduled = None
                        elif slot or (cliente_confirmou and start_dt):
                            # Cliente confirmou horário sugerido pela Íris - agenda direto
                            # OU cliente confirmou e temos um horário válido
                            # Se não tem slot mas tem start_dt e cliente confirmou, usa start_dt direto
                            if not slot and start_dt:
                                # Define end_dt se não estiver definido
                                if 'end_dt' not in locals() or end_dt is None:
                                    end_dt = start_dt + timedelta(minutes=30)
                                # Verifica se o horário está disponível antes de agendar
                                is_available = gcal_scheduler.is_free(
                                    cal_id,
                                    start_dt,
                                    end_dt,
                                    impersonate_email=impersonate_email
                                )
                                if not is_available:
                                    # Horário não está disponível, busca próximo slot
                                    safe_print(f"[FLUXO] [AVISO] Horário sugerido não está disponível, buscando próximo slot...")
                                    slot = gcal_scheduler.find_next_slot(
                                        calendar_id=cal_id,
                                        start_from=start_dt,
                                        duration_minutes=30,
                                        work_start=time(8, 0),
                                        work_end=time(17, 30),
                                        lunch_start=time(12, 0),
                                        lunch_end=time(13, 0),
                                        impersonate_email=impersonate_email
                                    )
                                    if slot:
                                        start_dt = slot["start"]
                                        end_dt = slot["end"]
                                        safe_print(f"[FLUXO] [OK] Próximo slot disponível encontrado: {start_dt.strftime('%d/%m/%Y %H:%M')}")
                            
                            # Cria evento
                            event_summary = "Reunião Silicon"
                            description = _summarize_data({"Setor": sector, **lead_data})
                            attendees = [email] if email else []
                            location = cidade
                            
                            print(f"[FLUXO] [CALENDAR] Criando evento no Google Calendar...")
                            print(f"[FLUXO] [CALENDAR] Horário: {start_dt.strftime('%d/%m/%Y %H:%M')} - {end_dt.strftime('%H:%M')}")
                            print(f"[FLUXO] [CALENDAR] Calendar ID: {cal_id}")
                            print(f"[FLUXO] [CALENDAR] Impersonate Email: {impersonate_email}")
                            print(f"[FLUXO] [CALENDAR] Summary: {event_summary}")
                            print(f"[FLUXO] [CALENDAR] Attendees: {attendees}")
                            print(f"[FLUXO] [CALENDAR] Location: {location}")
                            created = gcal_scheduler.create_event(
                                calendar_id=cal_id,
                                summary=event_summary,
                                description=description,
                                start_dt=start_dt,
                                end_dt=end_dt,
                                attendees=attendees,
                                location=location,
                                impersonate_email=impersonate_email
                            )
                            
                            if created:
                                when_txt = start_dt.strftime('%d/%m/%Y às %H:%M')
                                calendar_link = _extract_meeting_link(created)
                                event_id = created.get('id', 'N/A')
                                safe_print(f"[FLUXO] [OK][OK][OK] EVENTO CRIADO NO GOOGLE CALENDAR [OK][OK][OK]")
                                print(f"[FLUXO]    Event ID: {event_id}")
                                print(f"[FLUXO]    Data/Hora: {when_txt}")
                                print(f"[FLUXO]    Link: {calendar_link}")
                                print(f"[FLUXO]    Participantes: {', '.join(attendees) if attendees else 'Nenhum'}")
                                
                                seller_name = seller.get("name", "nosso consultor")
                                # Mensagem educada com link, agradecimento e oferta de ajuda
                                confirmation_msg = f"Perfeito! Agendei sua reunião online via Google Meet com o {seller_name} para {when_txt}.\n\n"
                                if calendar_link:
                                    confirmation_msg += f"Link da reunião: {calendar_link}\n\n"
                                else:
                                    raise RuntimeError("Evento criado sem link válido do Google Meet")
                                confirmation_msg += "Obrigada pelo contato! Você receberá um convite por email.\n\n"
                                confirmation_msg += "Posso ajudar em mais alguma coisa?"
                                
                                assistant_reply = confirmation_msg
                                
                                # Marca que a reunião foi agendada para usar na notificação do Slack
                                scheduling_success = True
                                created_event = created
                                start_dt_scheduled = start_dt
                                event_summary_text = event_summary
                                
                                # Atualiza histórico
                                if conversation_history.get(contact_id):
                                    last_msg = conversation_history[contact_id][-1]
                                    if last_msg.get("role") == "assistant":
                                        last_msg["content"] = confirmation_msg
                            else:
                                safe_print(f"[FLUXO] [ERRO] ERRO: Evento NÃO foi criado no Google Calendar")
                                scheduling_success = False
                                created_event = None
                                start_dt_scheduled = None
                        else:
                            safe_print(f"[FLUXO] [AVISO] Nenhum slot disponível encontrado no calendário")
                            scheduling_success = False
                            created_event = None
                            start_dt_scheduled = None
                    else:
                        # Cliente não sugeriu horário específico, busca próximo slot
                        print(f"[FLUXO] Buscando slot disponível a partir de: {start_dt.strftime('%d/%m/%Y %H:%M')}")
                        slot = gcal_scheduler.find_next_slot(
                            calendar_id=cal_id,
                            start_from=start_dt,
                            duration_minutes=30,
                            work_start=time(8, 0),
                            work_end=time(17, 30),
                            lunch_start=time(12, 0),
                            lunch_end=time(13, 0),
                            impersonate_email=impersonate_email
                        )
                        
                        if slot:
                            start_dt = slot["start"]
                            end_dt = slot["end"]
                            
                            # Cria evento
                            event_summary = "Reunião Silicon"
                            description = _summarize_data({"Setor": sector, **lead_data})
                            attendees = [email] if email else []
                            location = cidade
                            
                            print(f"[FLUXO] [CALENDAR] Slot encontrado: {start_dt.strftime('%d/%m/%Y %H:%M')} - {end_dt.strftime('%H:%M')}")
                            print(f"[FLUXO] [CALENDAR] Criando evento no Google Calendar...")
                            print(f"[FLUXO] [CALENDAR] Calendar ID: {cal_id}")
                            print(f"[FLUXO] [CALENDAR] Impersonate Email: {impersonate_email}")
                            print(f"[FLUXO] [CALENDAR] Summary: {event_summary}")
                            print(f"[FLUXO] [CALENDAR] Attendees: {attendees}")
                            print(f"[FLUXO] [CALENDAR] Location: {location}")
                            created = gcal_scheduler.create_event(
                                calendar_id=cal_id,
                                summary=event_summary,
                                description=description,
                                start_dt=start_dt,
                                end_dt=end_dt,
                                attendees=attendees,
                                location=location,
                                impersonate_email=impersonate_email
                            )
                            
                            if created:
                                when_txt = start_dt.strftime('%d/%m/%Y às %H:%M')
                                calendar_link = _extract_meeting_link(created)
                                event_id = created.get('id', 'N/A')
                                
                                # Verifica se é reagendamento
                                existing_event_id = calendar_events_by_contact.get(contact_id)
                                is_rescheduling = existing_event_id is not None
                                
                                if is_rescheduling:
                                    # Atualiza evento existente ao invés de criar novo
                                    try:
                                        print(f"[FLUXO] [REAGENDAR] Atualizando evento existente: {existing_event_id}")
                                        svc = gcal_scheduler.get_calendar_service(impersonate_email)
                                        event_update = {
                                            "start": {
                                                "dateTime": start_dt.isoformat(),
                                                "timeZone": "America/Sao_Paulo"
                                            },
                                            "end": {
                                                "dateTime": end_dt.isoformat(),
                                                "timeZone": "America/Sao_Paulo"
                                            }
                                        }
                                        updated_event = svc.events().patch(
                                            calendarId=cal_id,
                                            eventId=existing_event_id,
                                            body=event_update
                                        ).execute()
                                        created = updated_event
                                        event_id = existing_event_id
                                        safe_print(f"[FLUXO] [OK][OK][OK] EVENTO ATUALIZADO NO GOOGLE CALENDAR [OK][OK][OK]")
                                        print(f"[FLUXO] [REAGENDAR] Evento atualizado com sucesso")
                                        
                                        # Notifica consultor sobre mudança de horário
                                        seller_name = seller.get("name", "nosso consultor")
                                        reschedule_msg = f"🔄 *Reagendamento*\n\nO cliente {nome or 'Cliente'} ({empresa or 'Empresa'}) pediu para trocar o horário da reunião.\n\n*Novo horário:* {when_txt}\n\n*Link da reunião:* {calendar_link if calendar_link else 'Ver no calendário'}"
                                        try:
                                            slack_id = seller.get("slack_user_id")
                                            if slack_id:
                                                slack_notify.notify_user(slack_id, reschedule_msg)
                                                print(f"[FLUXO] [REAGENDAR] Consultor notificado sobre mudança de horário")
                                        except Exception as e:
                                            print(f"[FLUXO] [REAGENDAR] [AVISO] Erro ao notificar consultor: {e}")
                                    except Exception as e:
                                        print(f"[FLUXO] [REAGENDAR] [ERRO] Erro ao atualizar evento: {e}")
                                        # Se falhar ao atualizar, cria novo evento
                                        print(f"[FLUXO] [REAGENDAR] Criando novo evento...")
                                        created = gcal_scheduler.create_event(
                                            calendar_id=cal_id,
                                            summary=event_summary,
                                            description=description,
                                            start_dt=start_dt,
                                            end_dt=end_dt,
                                            attendees=attendees,
                                            location=location,
                                            impersonate_email=impersonate_email
                                        )
                                        if created:
                                            event_id = created.get('id', 'N/A')
                                            calendar_events_by_contact[contact_id] = event_id
                                else:
                                    # Primeira vez criando evento - armazena event_id
                                    calendar_events_by_contact[contact_id] = event_id
                                    safe_print(f"[FLUXO] [OK][OK][OK] EVENTO CRIADO NO GOOGLE CALENDAR [OK][OK][OK]")
                                
                                print(f"[FLUXO] [CALENDAR] Event ID: {event_id}")
                                print(f"[FLUXO] [CALENDAR] Data/Hora: {when_txt}")
                                print(f"[FLUXO] [CALENDAR] Link: {calendar_link}")
                                print(f"[FLUXO] [CALENDAR] Participantes: {', '.join(attendees) if attendees else 'Nenhum'}")
                                print(f"[FLUXO] [CALENDAR] Location: {location}")
                                print(f"[FLUXO] [CALENDAR] Description (primeiros 200 chars): {description[:200] if description else 'N/A'}...")
                                
                                seller_name = seller.get("name", "nosso consultor")
                                # Mensagem educada com link, agradecimento e oferta de ajuda
                                if is_rescheduling:
                                    confirmation_msg = f"Perfeito! Reagendei sua reunião online via Google Meet com o {seller_name} para {when_txt}.\n\n"
                                else:
                                    confirmation_msg = f"Perfeito! Agendei sua reunião online via Google Meet com o {seller_name} para {when_txt}.\n\n"
                                if calendar_link:
                                    confirmation_msg += f"Link da reunião: {calendar_link}\n\n"
                                else:
                                    raise RuntimeError("Evento criado sem link válido do Google Meet")
                                confirmation_msg += "Obrigada pelo contato! Você receberá um convite por email.\n\n"
                                confirmation_msg += "Posso ajudar em mais alguma coisa?"
                                
                                assistant_reply = confirmation_msg
                                
                                # Marca que a reunião foi agendada para usar na notificação do Slack
                                scheduling_success = True
                                created_event = created
                                start_dt_scheduled = start_dt
                                event_summary_text = event_summary
                                
                                # Atualiza histórico
                                if conversation_history.get(contact_id):
                                    last_msg = conversation_history[contact_id][-1]
                                    if last_msg.get("role") == "assistant":
                                        last_msg["content"] = confirmation_msg
                            else:
                                safe_print(f"[FLUXO] [ERRO] ERRO: Evento NÃO foi criado no Google Calendar")
                                safe_print(f"[FLUXO] [ERRO] create_event retornou: {created}")
                                safe_print(f"[FLUXO] [ERRO] Verifique as credenciais do Google Calendar e permissões")
                                scheduling_success = False
                                created_event = None
                                start_dt_scheduled = None
                        else:
                            safe_print(f"[FLUXO] [AVISO] Nenhum slot disponível encontrado no calendário")
                            # Se não encontrou slot, oferece que o consultor vai chamar
                            seller_name = seller.get("name", "nosso consultor")
                            if not assistant_reply or "agendei" not in assistant_reply.lower():
                                fallback_msg = (
                                    f"Entendi. Já registrei sua solicitação com o {seller_name}. "
                                    "A equipe comercial vai seguir por aqui para combinar o melhor horário."
                                )
                                assistant_reply = fallback_msg
                                # Atualiza histórico
                                if conversation_history.get(contact_id):
                                    last_msg = conversation_history[contact_id][-1]
                                    if last_msg.get("role") == "assistant":
                                        last_msg["content"] = fallback_msg
                            scheduling_success = False
                            created_event = None
                            start_dt_scheduled = None
                else:
                    safe_print(f"[FLUXO] [AVISO] Vendedor sem email válido, não é possível agendar")
                    print(f"[FLUXO] [AVISO] Vendedor: {seller.get('name', 'N/A')}")
                    print(f"[FLUXO] [AVISO] Email: {seller.get('email', 'N/A')}")
                    print(f"[FLUXO] [AVISO] Email é fake/inválido: {is_fake_email if 'is_fake_email' in locals() else 'N/A'}")
                    # Não tenta agendar se não tem email válido
                    scheduling_success = False
                    created_event = None
                    start_dt_scheduled = None
            except Exception as e:
                if str(e) == "SKIP_SCHEDULING_PROTECTION":
                    safe_print(f"[FLUXO] [INFO] Agendamento pulado (proteção ativa)")
                else:
                    safe_print(f"[FLUXO] [ERRO] ERRO ao tentar agendar: {e}")
                    import traceback
                    traceback.print_exc()
            print(f"[FLUXO] {'-'*80}\n")
            
            # 2.4. Notifica no Slack SEMPRE (com status do agendamento)
            print(f"[FLUXO] [SLACK] ETAPA 2.4: NOTIFICANDO NO SLACK")
            print(f"[FLUXO] {'-'*80}")
            seller = seller_by_contact.get(contact_id) or {}
            print(f"[FLUXO] [SLACK] Seller encontrado: {seller.get('name', 'N/A')}")
            print(f"[FLUXO] [SLACK] Slack User ID: {seller.get('slack_user_id', 'N/A')}")
            print(f"[FLUXO] [SLACK] Email: {seller.get('email', 'N/A')}")
            print(f"[FLUXO] [SLACK] Status do agendamento:")
            print(f"[FLUXO] [SLACK]    - scheduling_success: {scheduling_success}")
            print(f"[FLUXO] [SLACK]    - created_event: {'Sim' if created_event else 'Não'}")
            print(f"[FLUXO] [SLACK]    - start_dt_scheduled: {start_dt_scheduled.strftime('%d/%m/%Y %H:%M') if start_dt_scheduled else 'N/A'}")
            print(f"[FLUXO] [SLACK]    - reuniao_urgente: {reuniao_urgente}")
            print(f"[FLUXO] [SLACK]    - cliente_nao_quer_reuniao: {cliente_nao_quer_reuniao}")
            
            # Prioriza email se slack_user_id for DM channel ID (começa com 'D')
            # DM channel IDs são mais propensos a falhar se o bot não tiver conversado antes
            slack_user_id = seller.get("slack_user_id")
            email = seller.get("email")
            
            # Se slack_user_id começa com 'D' (DM channel), tenta email primeiro
            if slack_user_id and str(slack_user_id).startswith('D') and email:
                safe_print(f"[FLUXO] [AVISO] Slack User ID é DM channel (D...), tentando email primeiro")
                slack_id = email
                fallback_id = slack_user_id
            else:
                slack_id = slack_user_id or email
                fallback_id = email if slack_id == slack_user_id else slack_user_id
            
                print(f"[FLUXO] [SLACK] Slack ID a ser usado (primário): {slack_id}")
                print(f"[FLUXO] [SLACK] Slack ID fallback: {fallback_id}")
                print(f"[FLUXO] [SLACK] Verificando se lead/deal foi criado...")
            if slack_id:
                # Garante que o lead foi criado no CRM antes de enviar mensagem
                # Para cidades: Pipedrive, para outros: Salesforce
                sf_link = ""
                pipedrive_link = ""
                sf_lead_id = None
                pipedrive_deal_id = None
                
                if sector_low == "cidades":
                    pipedrive_link = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
                    pipedrive_deal_id = (pipedrive_deals_by_contact.get(contact_id) or {}).get("id") or None
                else:
                    sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
                    sf_lead_id = (salesforce_leads_by_contact.get(contact_id) or {}).get("id") or None
                
                # Se o lead/deal não foi criado ainda, cria agora
                if sector_low == "cidades":
                    pipedrive_deal_id = (pipedrive_deals_by_contact.get(contact_id) or {}).get("id") or None
                    print(f"[FLUXO] [PIPEDRIVE] Verificando deal existente: {pipedrive_deal_id or 'NÃO EXISTE'}")
                    if not pipedrive_deal_id:
                        safe_print(f"[FLUXO] [PIPEDRIVE] [AVISO] Deal não foi criado ainda, criando agora no Pipedrive...")
                        print(f"[FLUXO] [PIPEDRIVE] Dados do lead:")
                        print(f"[FLUXO] [PIPEDRIVE]    - Nome: {lead_data.get('nome') or lead_data.get('contact_name', 'N/A')}")
                        print(f"[FLUXO] [PIPEDRIVE]    - Email: {lead_data.get('email', 'N/A')}")
                        print(f"[FLUXO] [PIPEDRIVE]    - Telefone: {lead_data.get('telefone') or lead_data.get('phone', 'N/A')}")
                        print(f"[FLUXO] [PIPEDRIVE]    - Empresa: {lead_data.get('empresa') or lead_data.get('company', 'N/A')}")
                        print(f"[FLUXO] [PIPEDRIVE]    - Setor: {sector}")
                        print(f"[FLUXO] [PIPEDRIVE]    - Owner ID: {pd_owner}")
                        try:
                            seller = seller_by_contact.get(contact_id) or {}
                            pd_owner = seller.get("pipedrive_user_id")
                            # Gera resumo da conversa
                            summary = _summarize_data({"Setor": sector, **lead_data})
                            
                            deal_id = crm.create_person_and_deal_pipedrive({
                                "contact_name": lead_data.get("nome") or lead_data.get("contact_name"),
                                "email": lead_data.get("email"),
                                "phone": lead_data.get("telefone") or lead_data.get("phone"),
                                "sector": sector,
                                "company": lead_data.get("empresa") or lead_data.get("company"),
                                "city": lead_data.get("cidade") or lead_data.get("city"),
                                "cidade": lead_data.get("cidade") or lead_data.get("city"),
                                "source": "WhatsApp",
                                "summary": summary
                            }, owner_id=pd_owner)
                            if deal_id:
                                pipedrive_url = os.getenv('PIPEDRIVE_BASE_URL', 'https://example.pipedrive.com').rstrip('/')
                                pipedrive_link = f"{pipedrive_url}/deal/{deal_id}"
                                with global_lock:
                                    pipedrive_deals_by_contact[contact_id] = {
                                        "id": deal_id,
                                        "link": pipedrive_link
                                    }
                                safe_print(f"[FLUXO] [PIPEDRIVE] [OK] Deal criado no Pipedrive (Deal ID: {deal_id})")
                                print(f"[FLUXO] [PIPEDRIVE] Link: {pipedrive_link}")
                            else:
                                safe_print(f"[FLUXO] [PIPEDRIVE] [ERRO] ERRO: Deal NÃO foi criado no Pipedrive")
                                safe_print(f"[FLUXO] [PIPEDRIVE] [ERRO] create_person_and_deal_pipedrive retornou None")
                        except Exception as e:
                            safe_print(f"[FLUXO] [ERRO] ERRO ao criar deal no Pipedrive: {e}")
                            import traceback
                            traceback.print_exc()
                    else:
                        pipedrive_link = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
                else:
                    if not sf_lead_id:
                        safe_print(f"[FLUXO] [SALESFORCE] [AVISO] Lead não foi criado ainda, criando agora no Salesforce...")
                        print(f"[FLUXO] [SALESFORCE] Dados do lead:")
                        print(f"[FLUXO] [SALESFORCE]    - Nome: {lead_data.get('nome', 'N/A')}")
                        print(f"[FLUXO] [SALESFORCE]    - Email: {lead_data.get('email', 'N/A')}")
                        print(f"[FLUXO] [SALESFORCE]    - Telefone: {lead_data.get('telefone') or lead_data.get('phone', 'N/A')}")
                        print(f"[FLUXO] [SALESFORCE]    - Empresa: {lead_data.get('empresa') or lead_data.get('company', 'N/A')}")
                        print(f"[FLUXO] [SALESFORCE]    - Cidade: {lead_data.get('cidade') or lead_data.get('city', 'N/A')}")
                        print(f"[FLUXO] [SALESFORCE]    - Estado: {lead_data.get('estado') or lead_data.get('state', 'N/A')}")
                        print(f"[FLUXO] [SALESFORCE]    - Setor: {sector}")
                        try:
                            seller = seller_by_contact.get(contact_id) or {}
                            owner_id = seller.get("salesforce_user_id")
                            print(f"[FLUXO] [SALESFORCE] Owner ID: {owner_id or 'N/A'}")
                            lead_data_prepared = _prepare_salesforce_data(lead_data, sector)
                            print(f"[FLUXO] [SALESFORCE] Dados preparados para Salesforce: {list(lead_data_prepared.keys())}")
                            summary_text = _summarize_data({"Setor": sector, **lead_data})
                            summary_comentario = f"Resumo da conversa via WhatsApp:\n\n{summary_text}"
                            print(f"[FLUXO] [SALESFORCE] Criando lead...")
                            
                            lead_id = crm.create_lead_salesforce(lead_data_prepared, owner_id=owner_id, sector=sector, summary=summary_comentario)
                            if lead_id:
                                with global_lock:
                                    salesforce_leads_by_contact[contact_id] = {
                                        "id": lead_id,
                                        "link": _build_sf_lead_link(lead_id)
                                    }
                                sf_link = _build_sf_lead_link(lead_id)
                                sf_lead_id = lead_id
                                safe_print(f"[FLUXO] [SALESFORCE] [OK] Lead criado no Salesforce (Lead ID: {lead_id})")
                                print(f"[FLUXO] [SALESFORCE] Link: {sf_link}")
                            else:
                                safe_print(f"[FLUXO] [SALESFORCE] [ERRO] ERRO: Lead NÃO foi criado no Salesforce")
                                safe_print(f"[FLUXO] [SALESFORCE] [ERRO] create_lead_salesforce retornou None")
                                safe_print(f"[FLUXO] [SALESFORCE] [ERRO] Verifique as credenciais do Salesforce e permissões")
                        except Exception as e:
                            safe_print(f"[FLUXO] [ERRO] ERRO ao criar lead no Salesforce: {e}")
                            import traceback
                            traceback.print_exc()
                    else:
                        sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
                
                summary = _summarize_data({"Setor": sector, **lead_data})
                
                # Monta mensagem única e completa usando a função unificada
                msg = _build_slack_message(
                    summary=summary,
                    scheduling_success=scheduling_success,
                    created_event=created_event,
                    start_dt_scheduled=start_dt_scheduled,
                    reuniao_urgente=reuniao_urgente,
                    cliente_nao_quer_reuniao=cliente_nao_quer_reuniao,
                    sf_link=sf_link,
                    pipedrive_link=pipedrive_link
                )

                if reuniao_urgente:
                    phone_for_slack = telefone or contact_id
                    recent_excerpt = _recent_conversation_excerpt(contact_id, limit=6) or "Sem histórico recente."
                    msg = (
                        f"{msg}\n\n"
                        f"[URGENTE] *Telefone do cliente:* {phone_for_slack}\n"
                        f"[URGENTE] *Resumo recente da conversa:*\n{recent_excerpt}"
                    )
                
                # Logs detalhados
                if scheduling_success and created_event and start_dt_scheduled:
                    when_txt = start_dt_scheduled.strftime('%d/%m/%Y às %H:%M')
                    calendar_link = created_event.get('htmlLink', '')
                    event_id = created_event.get('id', 'N/A')
                    print(f"[FLUXO] Status: Reunião AGENDADA")
                    print(f"[FLUXO]    Event ID: {event_id}")
                    print(f"[FLUXO]    Data/Hora: {when_txt}")
                    print(f"[FLUXO]    Calendar Link: {calendar_link}")
                    print(f"[FLUXO]    Salesforce Link: {sf_link}")
                elif reuniao_urgente:
                    print(f"[FLUXO] Status: Reunião URGENTE - Consultor deve responder rápido")
                elif cliente_nao_quer_reuniao:
                    print(f"[FLUXO] Status: Cliente NÃO quis reunião")
                else:
                    print(f"[FLUXO] Status: Reunião NÃO agendada (sem slot ou erro)")
                
                print(f"[FLUXO] Slack ID: {slack_id}")
                print(f"[FLUXO] Salesforce Lead ID: {sf_lead_id}")
                print(f"[FLUXO] [SLACK] Mensagem a ser enviada ({len(msg)} caracteres):")
                print(f"[FLUXO] [SLACK] {msg}")
                print(f"[FLUXO] [SLACK] Enviando notificação...")
                
                try:
                    print(f"[FLUXO] [SLACK] [TENTANDO] Tentando enviar notificação no Slack...")
                    print(f"[FLUXO] [SLACK] [TENTANDO] Destinatário: {slack_id}")
                    result = slack_notify.notify_user(slack_id, msg)
                    print(f"[FLUXO] [SLACK] [RESULTADO] notify_user retornou: {result}")
                    if result:
                        safe_print(f"[FLUXO] [OK][OK][OK] NOTIFICAÇÃO ENVIADA NO SLACK [OK][OK][OK]")
                        print(f"[FLUXO]    Destinatário: {slack_id}")
                        print(f"[FLUXO]    Resultado: {result}")
                    else:
                        safe_print(f"[FLUXO] [ERRO] ERRO: notify_user retornou False")
                        print(f"[FLUXO]    Tentando novamente com fallback...")
                        # Tenta novamente com fallback_id se disponível
                        if fallback_id and slack_id != fallback_id:
                            try:
                                print(f"[FLUXO] [TENTANDO] Tentando com fallback: {fallback_id}")
                                result2 = slack_notify.notify_user(fallback_id, msg)
                                if result2:
                                    safe_print(f"[FLUXO] [OK][OK][OK] NOTIFICAÇÃO ENVIADA NO SLACK (via fallback) [OK][OK][OK]")
                                else:
                                    safe_print(f"[FLUXO] [ERRO] Falha também com fallback")
                            except Exception as e2:
                                safe_print(f"[FLUXO] [ERRO] ERRO ao tentar com fallback: {e2}")
                        else:
                            print(f"[FLUXO]    Verifique se SLACK_BOT_TOKEN está configurado no .env")
                            print(f"[FLUXO]    Verifique se o slack_id está correto: {slack_id}")
                except Exception as e:
                    safe_print(f"[FLUXO] [ERRO] ERRO ao enviar notificação no Slack: {e}")
                    import traceback
                    error_trace = traceback.format_exc()
                    try:
                        safe_print(f"[FLUXO] [ERRO] Traceback:")
                        safe_print(error_trace)
                    except UnicodeEncodeError:
                        error_trace_safe = error_trace.encode('ascii', 'replace').decode('ascii')
                        safe_print(f"[FLUXO] [ERRO] Traceback (sanitizado):")
                        safe_print(error_trace_safe)
                    # Tenta novamente com fallback_id
                    if fallback_id and slack_id != fallback_id:
                        try:
                            print(f"[FLUXO] [TENTANDO] Tentando novamente com fallback: {fallback_id}")
                            result2 = slack_notify.notify_user(fallback_id, msg)
                            if result2:
                                safe_print(f"[FLUXO] [OK][OK][OK] NOTIFICAÇÃO ENVIADA NO SLACK (via fallback, após erro) [OK][OK][OK]")
                        except Exception as e2:
                            safe_print(f"[FLUXO] [ERRO] ERRO também com fallback: {e2}")

                if reuniao_urgente:
                    try:
                        gaby_ok = slack_notify.notify_user(REVIEWER_SLACK_USER_ID, msg)
                        if gaby_ok:
                            print(f"[FLUXO] [SLACK] [OK] Notificacao urgente enviada para revisor interno ({REVIEWER_SLACK_USER_ID})")
                        else:
                            print(f"[FLUXO] [SLACK] [ERRO] Falha ao enviar notificacao urgente para revisor interno ({REVIEWER_SLACK_USER_ID})")
                    except Exception as gaby_error:
                        print(f"[FLUXO] [SLACK] [ERRO] Erro ao notificar Internal Reviewer: {gaby_error}")
            else:
                safe_print(f"[FLUXO] [AVISO] Nenhum slack_id disponível para notificar")
                print(f"[FLUXO]    Vendedor: {seller.get('name', 'N/A')}")
                print(f"[FLUXO]    Slack User ID: {seller.get('slack_user_id', 'N/A')}")
                print(f"[FLUXO]    Email: {seller.get('email', 'N/A')}")
                if reuniao_urgente:
                    try:
                        gaby_ok = slack_notify.notify_user(REVIEWER_SLACK_USER_ID, msg)
                        if gaby_ok:
                            print(f"[FLUXO] [SLACK] [OK] Notificacao urgente enviada para revisor interno ({REVIEWER_SLACK_USER_ID})")
                        else:
                            print(f"[FLUXO] [SLACK] [ERRO] Falha ao enviar notificacao urgente para revisor interno ({REVIEWER_SLACK_USER_ID})")
                    except Exception as gaby_error:
                        print(f"[FLUXO] [SLACK] [ERRO] Erro ao notificar Internal Reviewer: {gaby_error}")
            print(f"[FLUXO] {'-'*80}\n")
            
            print(f"[FLUXO] {'='*80}")
            print(f"[FLUXO] ===== FIM DO FLUXO PRINCIPAL =====")
            print(f"[FLUXO] {'='*80}\n")
        
        # Tratamento de "não quer reunião" apenas se dados não estão completos (caso especial)
        if actions.get("no_meeting_wanted") and actions.get("needs_slack_notification") and not dados_completos:
            # Notifica vendedor no Slack mesmo sem dados completos
            seller = seller_by_contact.get(contact_id) or {}
            # Tenta usar email se o slack_user_id começar com 'D' (DM ID pode não funcionar)
            slack_id = seller.get("slack_user_id")
            if slack_id and slack_id.startswith('D'):
                # Se for DM ID, tenta usar email como fallback
                email = seller.get("email")
                if email:
                    safe_print(f"[FLUXO] [AVISO] Slack ID é DM channel (D...), tentando usar email: {email}")
                    slack_id = email
            elif not slack_id:
                slack_id = seller.get("email")
            if slack_id:
                lead_data = lead_data_by_contact.get(contact_id, {})
                # Normaliza formato dos dados
                if isinstance(lead_data, dict) and "data" in lead_data:
                    lead_data_dict = lead_data.get("data", {})
                    sector_for_slack = lead_data.get("sector") or lead_data_dict.get("setor")
                else:
                    lead_data_dict = lead_data
                    sector_for_slack = lead_data_dict.get("setor")
                summary = _summarize_data({"Setor": sector_for_slack or "N/A", **lead_data_dict})
                sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
                # Para cidades: Pipedrive, para outros: Salesforce
                sector_low_slack = (sector_for_slack or "").lower()
                if sector_low_slack == "cidades":
                    pipedrive_link = (pipedrive_deals_by_contact.get(contact_id) or {}).get("link") or ""
                    sf_link = ""
                else:
                    sf_link = (salesforce_leads_by_contact.get(contact_id) or {}).get("link") or ""
                    pipedrive_link = ""
                
                msg = _build_slack_message(
                    summary=summary,
                    scheduling_success=False,
                    created_event=None,
                    start_dt_scheduled=None,
                    reuniao_urgente=False,
                    cliente_nao_quer_reuniao=True,
                    sf_link=sf_link,
                    pipedrive_link=pipedrive_link
                )
                try:
                    slack_notify.notify_user(slack_id, msg)
                    print(f"[SLACK] Notificação enviada para {slack_id}")
                except Exception as e:
                    print(f"[SLACK] Erro ao enviar notificação: {e}")
        
        # Código duplicado removido - agora usa o novo fluxo acima (linhas 1742-1920)
        
        # Verifica se assistant_reply foi atualizado com confirmação de agendamento ou horário sugerido
        # (já deve ter sido atualizado no bloco de agendamento, mas verifica como fallback)
        if conversation_history.get(contact_id):
            last_msg = conversation_history[contact_id][-1]
            if last_msg.get("role") == "assistant":
                last_content = last_msg.get("content", "")
                # Se a última mensagem contém confirmação e assistant_reply não, atualiza
                if ("agendei" in last_content.lower() or "link do evento" in last_content.lower()):
                    if "agendei" not in assistant_reply.lower():
                        assistant_reply = last_content
                        safe_print(f"[REPLY] [OK] Usando confirmação do histórico: {assistant_reply[:150]}...")
                # Se a última mensagem contém horário sugerido e assistant_reply não, atualiza
                elif any(word in last_content.lower() for word in ["que tal", "às", "horas", "hora", "funciona pra você", "te serve"]) and not any(word in assistant_reply.lower() for word in ["que tal", "às", "horas", "hora"]):
                    assistant_reply = last_content
                    safe_print(f"[REPLY] [OK] Usando horário sugerido do histórico: {assistant_reply[:150]}...")
        
        # Log final antes de retornar
        if "agendei" in assistant_reply.lower():
            safe_print(f"[REPLY] [OK][OK][OK] RETORNANDO RESPOSTA COM CONFIRMAÇÃO DE AGENDAMENTO [OK][OK][OK]")
        else:
            safe_print(f"[REPLY] [AVISO] Resposta não contém confirmação: {assistant_reply[:150]}...")
        
        print(f"[REPLY] [ENVIANDO] Retornando resposta final ({len(assistant_reply)} chars)")
        payload: Dict[str, Any] = {"reply": _sanitize_reply(assistant_reply)}
        if response_automation and isinstance(response_automation, dict):
            payload["automation"] = response_automation
        return payload
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"[ERROR] ========== ERRO NO /reply ==========")
        print(f"[ERROR] Tipo: {type(e).__name__}")
        print(f"[ERROR] Mensagem: {e}")
        import traceback
        error_trace = traceback.format_exc()
        safe_print(f"[ERROR] Traceback completo:")
        safe_print(error_trace)
        print(f"[ERROR] ====================================")
        # Retorna resposta de fallback ao invés de quebrar
        try:
            return {"reply": "Desculpe, ocorreu um erro ao processar sua mensagem. Tente novamente em alguns instantes."}
        except:
            raise HTTPException(status_code=500, detail=f"Erro ao processar mensagem: {e}")
    finally:
        try:
            with global_lock:
                run_lock_by_contact.pop(contact_id, None)
                
                # Salva estado após processar mensagem de forma thread-safe
                conversation_persistence.save_conversation_state(
                    conversation_history,
                    lead_data_by_contact,
                    scheduling_sessions,
                    seller_by_contact,
                    salesforce_leads_by_contact,
                    pipedrive_deals_by_contact,
                    calendar_events_by_contact
                )
        except:
            pass


@app.get("/")
def health():
    return {"status": "ok", "model": "deepseek-chat", "system": "DeepSeek-V3.2-Speciale"}

@app.get("/lead-data/{contact_id}")
def get_lead_data(contact_id: str):
    """Retorna os dados coletados do lead"""
    data = lead_data_by_contact.get(contact_id, {})
    seller = seller_by_contact.get(contact_id)
    sf_lead = salesforce_leads_by_contact.get(contact_id)
    return {
        "contact_id": contact_id,
        "data": data,
        "seller": seller,
        "salesforce_lead": sf_lead,
        "has_salesforce_lead": contact_id in salesforce_leads_by_contact
    }

@app.post("/describe-image")
def describe_image(req: DescribeImageRequest):
    try:
        import base64

        local_client = _ensure_openai_client()
        raw_b64 = (req.image_b64 or "").strip()
        if not raw_b64:
            return {"description": ""}

        image_mime = (req.image_mime or "").strip() or "image/jpeg"
        if raw_b64.startswith("data:") and "," in raw_b64:
            header, payload = raw_b64.split(",", 1)
            raw_b64 = payload
            if ";base64" in header and header.startswith("data:"):
                image_mime = header.replace("data:", "").replace(";base64", "").strip() or image_mime

        # Valida base64 para evitar chamadas inválidas ao modelo
        base64.b64decode(raw_b64)
        data_uri = f"data:{image_mime};base64,{raw_b64}"

        caption = (req.caption or "").strip()
        prompt = (
            "Descreva detalhadamente a imagem em português brasileiro. "
            "Inclua objetos, contexto, texto visível, números, códigos, dados pessoais visíveis, "
            "informações técnicas e qualquer detalhe útil para atendimento comercial. "
            "Se houver documento, extraia os campos identificáveis."
        )
        if caption:
            prompt += f" Legenda enviada pelo cliente: {caption}"

        description = ""
        try:
            response = local_client.responses.create(
                model=IMAGE_DESCRIPTION_MODEL,
                input=[
                    {
                        "role": "user",
                        "content": [
                            {"type": "input_text", "text": prompt},
                            {"type": "input_image", "image_url": data_uri},
                        ],
                    }
                ],
            )
            description = str(getattr(response, "output_text", "") or "").strip()
        except Exception:
            completion = local_client.chat.completions.create(
                model=IMAGE_DESCRIPTION_MODEL,
                messages=[
                    {"role": "system", "content": "Você é um assistente que descreve imagens com alta precisão."},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": prompt},
                            {"type": "image_url", "image_url": {"url": data_uri}},
                        ],
                    },
                ],
            )
            content = completion.choices[0].message.content
            if isinstance(content, str):
                description = content.strip()
            elif isinstance(content, list):
                parts = []
                for item in content:
                    if isinstance(item, dict):
                        txt = item.get("text") or item.get("content") or ""
                        if txt:
                            parts.append(str(txt).strip())
                description = "\n".join([p for p in parts if p]).strip()

        return {"description": description}
    except HTTPException:
        raise
    except Exception as e:
        safe_print(f"[DESCRIBE_IMAGE] [ERRO] {e}")
        return {"description": ""}

@app.post("/transcribe")
def transcribe(req: TranscribeRequest):
    use_openai = ensure_openai_or_offline()
    try:
        import base64
        from io import BytesIO
        b64 = (req.audio_b64 or "")
        if "," in b64 and b64.strip().startswith("data:"):
            b64 = b64.split(",", 1)[1]
        raw = base64.b64decode(b64)
        bio = BytesIO(raw)
        name = "audio.ogg"
        m = (req.audio_mime or "").lower()
        if "wav" in m:
            name = "audio.wav"
        elif "mp3" in m:
            name = "audio.mp3"
        elif "m4a" in m:
            name = "audio.m4a"
        bio.name = name
        try:
            r = client.audio.transcriptions.create(model="gpt-4o-mini-transcribe", file=bio)
        except Exception:
            r = client.audio.transcriptions.create(model="whisper-1", file=bio)
        txt = getattr(r, "text", "") or getattr(r, "output_text", "") or ""
        return {"text": txt}
    except Exception as e:
        return {"text": ""}

class ResetContactRequest(BaseModel):
    contact_id: str

RESET_ALLOWED_CONTACTS = {"5511999999999"}


def _digits_only_phone(value: Optional[str]) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if "@" in raw:
        raw = raw.split("@", 1)[0]
    if ":" in raw:
        raw = raw.split(":", 1)[0]
    return re.sub(r"\D", "", raw)


def _canonical_reset_phone(value: Optional[str]) -> str:
    digits = _digits_only_phone(value)
    if not digits:
        return ""
    if not digits.startswith("55"):
        digits = f"55{digits}"
    if len(digits) < 12:
        return digits
    body = digits[2:]
    ddd = body[:2]
    local = body[2:]
    if len(local) >= 9:
        local = local[:9]
    elif len(local) == 8 and not local.startswith("9"):
        local = f"9{local}"
    if len(ddd) == 2 and len(local) == 9:
        return f"55{ddd}{local}"
    return digits


def _is_delivery_issue_message(text: Optional[str]) -> bool:
    low = str(text or "").strip().lower()
    if not low:
        return False
    phrases = [
        "não chegou",
        "nao chegou",
        "não recebi",
        "nao recebi",
        "não veio",
        "nao veio",
        "não apareceu",
        "nao apareceu",
        "não recebi sua mensagem",
        "nao recebi sua mensagem",
        "não recebi suas mensagens",
        "nao recebi suas mensagens",
    ]
    return any(phrase in low for phrase in phrases)


def _get_last_assistant_message(contact_id: str) -> str:
    history = conversation_history.get(contact_id) or []
    for message in reversed(history):
        if message.get("role") != "assistant":
            continue
        content = str(message.get("content", "") or "").strip()
        if content:
            return content
    return ""


def _expand_reset_variants(value: Optional[str]) -> set[str]:
    normalized = _digits_only_phone(value)
    if not normalized:
        return set()
    if not normalized.startswith("55"):
        normalized = f"55{normalized}"
    body = normalized[2:]
    variants = {normalized}
    for ddd_len in (2, 3):
        if len(body) == ddd_len + 8:
            ddd = body[:ddd_len]
            local8 = body[ddd_len:]
            variants.add(f"55{ddd}{local8}")
            variants.add(f"55{ddd}9{local8}")
        if len(body) == ddd_len + 9:
            ddd = body[:ddd_len]
            local9 = body[ddd_len:]
            if local9.startswith("9"):
                local8 = local9[1:]
                variants.add(f"55{ddd}{local8}")
                variants.add(f"55{ddd}9{local8}")
    return {_canonical_reset_phone(v) or v for v in variants}

@app.post("/reset-contact")
def reset_contact(req: ResetContactRequest):
    """Limpa todo o estado persistido de um contato na IA."""
    contact_id = (req.contact_id or "").strip()
    if not contact_id:
        raise HTTPException(status_code=400, detail="contact_id é obrigatório")

    aliases = {contact_id}
    if contact_id.endswith("@c.us"):
        aliases.add(contact_id[:-5])
    else:
        aliases.add(f"{contact_id}@c.us")

    canonical_contact = _canonical_reset_phone(contact_id[:-5] if contact_id.endswith("@c.us") else contact_id)
    allowed_reset_contacts = set()
    for allowed in RESET_ALLOWED_CONTACTS:
        allowed_reset_contacts.update(_expand_reset_variants(allowed))
    if canonical_contact not in allowed_reset_contacts:
        raise HTTPException(status_code=403, detail="reset indisponível para este número")

    with global_lock:
        removed_history = any(alias in conversation_history for alias in aliases)
        removed_data = any(alias in lead_data_by_contact for alias in aliases)
        removed_sched = any(alias in scheduling_sessions for alias in aliases)
        removed_seller = any(alias in seller_by_contact for alias in aliases)
        removed_sf = any(alias in salesforce_leads_by_contact for alias in aliases)
        removed_pd = any(alias in pipedrive_deals_by_contact for alias in aliases)
        removed_calendar = any(alias in calendar_events_by_contact for alias in aliases)

        for alias in aliases:
            conversation_history.pop(alias, None)
            lead_data_by_contact.pop(alias, None)
            scheduling_sessions.pop(alias, None)
            seller_by_contact.pop(alias, None)
            salesforce_leads_by_contact.pop(alias, None)
            pipedrive_deals_by_contact.pop(alias, None)
            calendar_events_by_contact.pop(alias, None)
            run_lock_by_contact.pop(alias, None)

        conversation_persistence.save_conversation_state(
            conversation_history,
            lead_data_by_contact,
            scheduling_sessions,
            seller_by_contact,
            salesforce_leads_by_contact,
            pipedrive_deals_by_contact,
            calendar_events_by_contact
        )
    safe_print(
        f"[RESET] Contato {contact_id} resetado. "
        f"history={removed_history}, data={removed_data}, sched={removed_sched}, seller={removed_seller}, "
        f"salesforce={removed_sf}, pipedrive={removed_pd}, calendar={removed_calendar}"
    )
    return {"ok": True, "contact_id": contact_id, "aliases": sorted(aliases), "reset": True}
