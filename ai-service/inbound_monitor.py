import time
import csv
import os
import threading
import requests
import json
import re
import random
from datetime import datetime, timedelta
from typing import Dict, Any, List, Set, Optional
from pathlib import Path
from simple_salesforce import Salesforce
from dotenv import load_dotenv

import crm
import deepseek_client

# Configuração
ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR.parent / "config.json"
LEADS_DIR = ROOT_DIR / "leads_inbound"
LEADS_DIR.mkdir(parents=True, exist_ok=True)
CSV_PATH = LEADS_DIR / "leads_inbound.csv"
PROCESSED_FILE = LEADS_DIR / "processed_leads.json"
FETCH_STATE_FILE = LEADS_DIR / "fetch_state.json"
RETRY_STATE_FILE = LEADS_DIR / "delivery_retry_state.json"
WHATSAPP_API_URL = "http://localhost:3000/send-message"

RETRY_BASE_SECONDS = int(os.getenv("INBOUND_RETRY_BASE_SECONDS", "60"))
RETRY_MAX_SECONDS = int(os.getenv("INBOUND_RETRY_MAX_SECONDS", "1800"))
CIRCUIT_FAILURE_THRESHOLD = int(os.getenv("INBOUND_CIRCUIT_FAILURE_THRESHOLD", "3"))
CIRCUIT_OPEN_SECONDS = int(os.getenv("INBOUND_CIRCUIT_OPEN_SECONDS", "300"))

# Variáveis globais compartilhadas
_salesforce_leads_by_contact = None
_lock = None
_conversation_history = None
_circuit_failures = 0
_circuit_open_until: Optional[datetime] = None

def _load_env_once():
    load_dotenv(dotenv_path=str(Path(__file__).resolve().parents[1] / '.env'))

def init_monitor(
    salesforce_leads_map: Dict[str, Any],
    lock: threading.Lock,
    conversation_history_map: Optional[Dict[str, Any]] = None,
):
    """Inicializa o monitor com as referências compartilhadas"""
    global _salesforce_leads_by_contact, _lock, _conversation_history
    _salesforce_leads_by_contact = salesforce_leads_map
    _lock = lock
    _conversation_history = conversation_history_map
    
    # Inicia a thread de monitoramento (consumidor)
    monitor_thread = threading.Thread(target=_monitor_loop, daemon=True)
    monitor_thread.start()
    print("[INBOUND] Monitor de leads iniciado em background")

    # Inicia a thread de busca no Salesforce (produtor)
    fetch_thread = threading.Thread(target=_fetch_leads_loop, daemon=True)
    fetch_thread.start()
    print("[INBOUND] Fetcher de leads do Salesforce iniciado em background")

def _load_processed_leads() -> Set[str]:
    """Carrega lista de IDs já processados"""
    if PROCESSED_FILE.exists():
        try:
            with open(PROCESSED_FILE, "r", encoding="utf-8") as f:
                return set(json.load(f))
        except:
            return set()
    return set()

def _save_processed_lead(lead_id: str):
    """Salva ID como processado"""
    processed = _load_processed_leads()
    processed.add(lead_id)
    PROCESSED_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(PROCESSED_FILE, "w", encoding="utf-8") as f:
        json.dump(list(processed), f)


def _load_retry_state() -> Dict[str, Dict[str, Any]]:
    if RETRY_STATE_FILE.exists():
        try:
            with open(RETRY_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def _save_retry_state(state: Dict[str, Dict[str, Any]]):
    RETRY_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(RETRY_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=True)


def _remove_retry_state_for_lead(lead_id: str, state: Dict[str, Dict[str, Any]]) -> bool:
    if lead_id in state:
        del state[lead_id]
        return True
    return False


def _parse_iso_datetime(raw_value: Optional[str]) -> Optional[datetime]:
    text = str(raw_value or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except Exception:
        return None


def _compute_backoff_seconds(attempts: int) -> int:
    exp = max(0, attempts - 1)
    delay = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * (2 ** exp))
    jitter = random.uniform(0.9, 1.1)
    return max(RETRY_BASE_SECONDS, int(delay * jitter))


def _is_retry_due(lead_id: str, state: Dict[str, Dict[str, Any]], now: datetime) -> bool:
    entry = state.get(lead_id)
    if not isinstance(entry, dict):
        return True
    next_attempt_at = _parse_iso_datetime(entry.get("next_attempt_at"))
    if next_attempt_at is None:
        return True
    return now >= next_attempt_at


def _register_retry_failure(
    lead_id: str,
    state: Dict[str, Dict[str, Any]],
    now: datetime,
    error: str,
) -> Dict[str, Any]:
    entry = state.get(lead_id) if isinstance(state.get(lead_id), dict) else {}
    attempts = int(entry.get("attempts", 0)) + 1
    wait_seconds = _compute_backoff_seconds(attempts)
    next_attempt_at = now + timedelta(seconds=wait_seconds)
    updated = {
        "attempts": attempts,
        "last_error": str(error or "")[:350],
        "last_attempt_at": now.isoformat(),
        "next_attempt_at": next_attempt_at.isoformat(),
    }
    state[lead_id] = updated
    return updated


def _is_circuit_open(now: datetime) -> bool:
    return _circuit_open_until is not None and now < _circuit_open_until


def _register_transport_success():
    global _circuit_failures, _circuit_open_until
    _circuit_failures = 0
    _circuit_open_until = None


def _register_transport_failure(now: datetime):
    global _circuit_failures, _circuit_open_until
    _circuit_failures += 1
    if _circuit_failures >= CIRCUIT_FAILURE_THRESHOLD:
        _circuit_open_until = now + timedelta(seconds=CIRCUIT_OPEN_SECONDS)
        print(
            f"[INBOUND] Circuit breaker aberto ate {_circuit_open_until.isoformat()} "
            f"apos {_circuit_failures} falhas de conexao com WhatsApp Bot."
        )


def _mark_lead_as_spoken(lead_id: str):
    """Marca o lead como Falado=1 no CSV após envio bem-sucedido."""
    if not CSV_PATH.exists():
        return
    try:
        with open(CSV_PATH, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            fieldnames = reader.fieldnames or []
            rows = list(reader)

        if not fieldnames:
            return

        changed = False
        for row in rows:
            if str(row.get("Id", "")).strip() == str(lead_id).strip():
                if str(row.get("Falado", "0")).strip() != "1":
                    row["Falado"] = "1"
                    changed = True
                if str(row.get("Novo", "1")).strip() != "0":
                    row["Novo"] = "0"
                    changed = True

        if not changed:
            return

        with open(CSV_PATH, "w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
    except Exception as e:
        print(f"[INBOUND] Erro ao atualizar Falado no CSV para lead {lead_id}: {e}")

def _get_last_fetch_time() -> datetime:
    """Recupera a última data de busca"""
    if FETCH_STATE_FILE.exists():
        try:
            with open(FETCH_STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                last_time_str = data.get("last_fetch_time")
                if last_time_str:
                    return datetime.fromisoformat(last_time_str)
        except:
            pass
    # Se não existir, retorna 24 horas atrás como padrão
    return datetime.utcnow() - timedelta(hours=24)

def _save_last_fetch_time(dt: datetime):
    """Salva a última data de busca"""
    FETCH_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(FETCH_STATE_FILE, "w", encoding="utf-8") as f:
        json.dump({"last_fetch_time": dt.isoformat()}, f)

def _only_digits(value: Optional[str]) -> str:
    return "".join(filter(str.isdigit, str(value or "")))


def _normalize_phone(phone: Optional[str]) -> str:
    """Normaliza telefone BR para 55 + DDD + 9 dígitos."""
    raw = str(phone or "")
    digits = _only_digits(raw)
    if not digits:
        return ""

    br_candidates = re.findall(r"55\d{10,12}", digits)
    if br_candidates:
        digits = br_candidates[0]

    body = digits[2:] if digits.startswith("55") else digits
    if len(body) >= 11:
        body = body[:11]
    elif len(body) >= 10:
        body = body[:10]
    else:
        return ""

    ddd = body[:2]
    local = body[2:]
    if len(local) == 8:
        local = "9" + local
    elif len(local) > 9:
        local = local[:9]

    if len(ddd) != 2 or len(local) != 9:
        return ""

    return f"55{ddd}{local}"


def _expand_allow_variants(phone: Optional[str]) -> Set[str]:
    normalized = _normalize_phone(phone)
    if not normalized or not normalized.startswith("55"):
        return set()

    body = normalized[2:]
    variants: Set[str] = {normalized}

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

    return variants


def _load_allowed_contacts() -> Set[str]:
    allowed: Set[str] = set()

    def _fill(raw_value):
        allowed.update(_expand_allow_variants(raw_value))

    if CONFIG_PATH.exists():
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                config = json.load(f)
            raw = config.get("allowed_contacts", [])
            if isinstance(raw, list):
                for entry in raw:
                    _fill(entry)
        except Exception:
            pass

    env_raw = os.getenv("ALLOWED_CONTACTS", "")
    for part in env_raw.split(","):
        _fill(part)

    return allowed


ALLOWED_CONTACTS = _load_allowed_contacts()


def _is_allowed(phone: str) -> bool:
    if not phone:
        return False
    print(f"[INBOUND] Modo sem allowlist: permitindo envio para {phone}.")
    return True


def _has_non_system_messages(messages: Any) -> bool:
    """Retorna True quando existe troca real (user/assistant) no histórico."""
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        content = str(msg.get("content") or "").strip()
        if role and role != "system" and content:
            return True
    return False


def _last_non_system_message(messages: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(messages, list):
        return None
    for msg in reversed(messages):
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        content = str(msg.get("content") or "").strip()
        if role and role != "system" and content:
            return {"role": role, "content": content}
    return None


def _get_history_for_phone_no_lock(phone: str) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(_conversation_history, dict) or not phone:
        return None

    variants = set(_expand_allow_variants(phone))
    digits = _only_digits(phone)
    if digits:
        variants.add(digits)

    contact_ids: Set[str] = set()
    for variant in variants:
        if not variant:
            continue
        clean = variant.replace("@c.us", "")
        contact_ids.add(clean)
        contact_ids.add(f"{clean}@c.us")

    best_history = None
    best_len = -1
    for contact_id in contact_ids:
        hist = _conversation_history.get(contact_id)
        if not isinstance(hist, list):
            continue
        non_system_len = sum(
            1 for m in hist if isinstance(m, dict) and str(m.get("role") or "").strip().lower() != "system"
        )
        if non_system_len > best_len:
            best_history = hist
            best_len = non_system_len

    return best_history


def _contact_has_existing_conversation_no_lock(phone: str) -> bool:
    if not isinstance(_conversation_history, dict) or not phone:
        return False

    variants = set(_expand_allow_variants(phone))
    digits = _only_digits(phone)
    if digits:
        variants.add(digits)

    contact_ids: Set[str] = set()
    for variant in variants:
        if not variant:
            continue
        clean = variant.replace("@c.us", "")
        contact_ids.add(clean)
        contact_ids.add(f"{clean}@c.us")

    for contact_id in contact_ids:
        if _has_non_system_messages(_conversation_history.get(contact_id)):
            return True
    return False


def contact_has_existing_conversation(phone: str) -> bool:
    """Verifica se existe conversa prévia para o telefone informado."""
    if _lock is not None:
        with _lock:
            return _contact_has_existing_conversation_no_lock(phone)
    return _contact_has_existing_conversation_no_lock(phone)


def _build_history_excerpt(messages: List[Dict[str, Any]], max_items: int = 14) -> str:
    entries: List[str] = []
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = str(msg.get("role") or "").strip().lower()
        content = str(msg.get("content") or "").strip()
        if not content or role == "system":
            continue
        if len(content) > 260:
            content = content[:260] + "..."
        entries.append(f"{role}: {content}")
    return "\n".join(entries[-max_items:])


def _clean_ai_json_block(text: str) -> str:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*", "", raw, flags=re.IGNORECASE)
        raw = re.sub(r"\s*```$", "", raw)
    return raw.strip()


def _should_send_followup_for_existing_conversation(phone: str, nome: str) -> str:
    """Retorna mensagem para prosseguir conversa existente."""
    if _lock is not None:
        with _lock:
            history = _get_history_for_phone_no_lock(phone)
    else:
        history = _get_history_for_phone_no_lock(phone)

    if not history:
        first_name = str(nome or "tudo bem").strip()
        if first_name.lower() == "cliente":
            first_name = "tudo bem"
        return (
            f"Ola {first_name}! Vi seu contato e quero seguir com voce por aqui. "
            "Pode me atualizar no que precisa agora?"
        )

    excerpt = _build_history_excerpt(history)
    if not excerpt:
        first_name = str(nome or "tudo bem").strip()
        if first_name.lower() == "cliente":
            first_name = "tudo bem"
        return (
            f"Ola {first_name}! Vamos continuar por aqui. "
            "Me diga qual o proximo passo que voce prefere."
        )

    prompt = (
        "Você escreve APENAS a próxima mensagem da SDR Íris (Silicon) para CONTINUAR uma conversa já existente no WhatsApp.\n"
        "Regras:\n"
        "- Não usar abertura de primeiro contato ('Recebi sua solicitacao de contato').\n"
        "- Mensagem curta, natural, comercial e objetiva (máximo 2 linhas).\n"
        "- Foque em continuar o contexto do histórico recente.\n"
        "Retorne APENAS JSON válido:\n"
        "{\"message\": \"...\"}\n\n"
        f"Nome do contato: {nome or 'Cliente'}\n"
        f"Histórico recente:\n{excerpt}\n"
    )

    try:
        raw = deepseek_client.chat_completion(
            messages=[
                {"role": "system", "content": "Você retorna apenas JSON válido."},
                {"role": "user", "content": prompt},
            ],
            temperature=0.1,
            max_tokens=220,
            top_p=0.9,
            stream=False,
            timeout=30,
        )
        parsed = json.loads(_clean_ai_json_block(raw))
        message = str(parsed.get("message") or "").strip()
        if message:
            return message
    except Exception as e:
        print(f"[INBOUND] Falha ao decidir follow-up com IA: {e}")

    # Fallback sempre prossegue quando já há conversa.
    first_name = str(nome or "tudo bem").strip()
    if first_name.lower() == "cliente":
        first_name = "tudo bem"
    return (
        f"Ola {first_name}! Vamos continuar por aqui. "
        "Me diga como prefere seguir que eu te ajudo agora."
    )

def _fetch_leads_loop():
    """Loop que busca leads no Salesforce e popula o CSV"""
    print("[INBOUND] Iniciando loop de busca no Salesforce...")
    
    while True:
        try:
            _load_env_once()
            username = os.getenv('SALESFORCE_USERNAME')
            password = os.getenv('SALESFORCE_PASSWORD')
            token = os.getenv('SALESFORCE_SECURITY_TOKEN', '')
            domain = 'login'
            api_version = os.getenv('SALESFORCE_API_VERSION', '59.0')
            
            if not username or not password:
                print("[INBOUND] [ERRO] Credenciais Salesforce não encontradas. Fetcher pausado.")
                time.sleep(60)
                continue
                
            try:
                sf = Salesforce(username=username, password=password, security_token=token, domain=domain, version=api_version)
            except Exception as e:
                print(f"[INBOUND] [ERRO] Falha ao conectar no Salesforce: {e}")
                time.sleep(60)
                continue

            last_fetch = _get_last_fetch_time()
            # Formata para SOQL datetime format: YYYY-MM-DDThh:mm:ssZ
            last_fetch_str = last_fetch.strftime("%Y-%m-%dT%H:%M:%SZ")
            
            # Query para buscar leads novos inbound
            # Critérios: Estratégia = 'inbound' E Criado após a última busca
            query = f"""
                SELECT Id, Name, Phone, MobilePhone, Telefone_Inbound__c, LeadSource, CreatedDate 
                FROM Lead 
                WHERE Estrat_gia__c = 'inbound' 
                AND CreatedDate > {last_fetch_str}
                AND (LeadSource = NULL OR LeadSource != 'WhatsApp')
                ORDER BY CreatedDate ASC
            """
            
            print(f"[INBOUND] Buscando leads no Salesforce desde {last_fetch_str}...")
            try:
                result = sf.query(query)
                records = result.get('records', [])
                
                if records:
                    print(f"[INBOUND] Encontrados {len(records)} novos leads inbound.")
                    
                    # Carrega IDs já processados para evitar duplicidade no CSV
                    # (embora a query por data já deva evitar, é bom garantir)
                    existing_csv_ids = set()
                    if CSV_PATH.exists():
                        try:
                            with open(CSV_PATH, "r", encoding="utf-8") as f:
                                reader = csv.DictReader(f)
                                for row in reader:
                                    if row.get("Id"):
                                        existing_csv_ids.add(row.get("Id"))
                        except:
                            pass
                    
                    new_rows = []
                    max_created_date = last_fetch
                    
                    for lead in records:
                        lead_id = lead.get('Id')
                        lead_source = str(lead.get('LeadSource') or '').strip().lower()
                        if lead_source == "whatsapp":
                            continue
                        if lead_id in existing_csv_ids:
                            continue
                            
                        nome = lead.get('Name') or "Cliente"
                        telefone = (
                            lead.get("Telefone_Inbound__c")
                            or lead.get("MobilePhone")
                            or lead.get("Phone")
                            or ""
                        )
                        telefone_normalizado = _normalize_phone(telefone)
                        
                        # Atualiza max_created_date
                        created_date_str = lead.get('CreatedDate')
                        if created_date_str:
                            # Parse simples pois vem no formato ISO do SF
                            try:
                                # SF retorna algo como '2023-10-27T10:00:00.000+0000'
                                # Vamos simplificar e usar o timestamp atual se der erro, ou parsear
                                # Mas para salvar o checkpoint, o ideal é usar a data do registro
                                dt = datetime.strptime(created_date_str.split('.')[0], "%Y-%m-%dT%H:%M:%S")
                                if dt > max_created_date:
                                    max_created_date = dt
                            except:
                                pass

                        new_rows.append({
                            "Id": lead_id,
                            "Nome": nome,
                            "Novo": "1",
                            "Falado": "0",
                            # Adicionamos Telefone extra se quiser, mas o CSV original não tinha. 
                            # O monitor busca no SF se não tiver.
                            # Mas se já temos aqui, podemos salvar se o CSV aceitar colunas extras ou se modificarmos o header.
                            # O monitor original lê: lead.get("telefone") or lead.get("phone")
                            # Vamos adicionar "Telefone" ao CSV se não existir no header, ou apenas confiar no ID.
                            # O usuário disse: "c:\...\leads_inbound.csv é preenchido com outro arquivo... Id,Nome,Novo,Falado"
                            # Se eu adicionar Telefone, facilita. Vou tentar manter o padrão mas se puder adicionar é melhor.
                            # Vou adicionar Telefone para evitar roundtrip desnecessário.
                            "Telefone": telefone_normalizado
                        })
                    
                    if new_rows:
                        headers = ["Id", "Nome", "Novo", "Falado", "Telefone"]
                        existing_rows = []
                        if CSV_PATH.exists():
                            with open(CSV_PATH, "r", encoding="utf-8", newline='') as f:
                                reader = csv.DictReader(f)
                                for row in reader:
                                    existing_rows.append({col: row.get(col, "") for col in headers})

                        all_rows = existing_rows + new_rows
                        with open(CSV_PATH, "w", newline='', encoding="utf-8") as f:
                            writer = csv.DictWriter(f, fieldnames=headers)
                            writer.writeheader()
                            writer.writerows(all_rows)

                        print(f"[INBOUND] {len(new_rows)} leads adicionados ao CSV.")

                        # Atualiza checkpoint
                        _save_last_fetch_time(max_created_date)
                    
                else:
                    print("[INBOUND] Nenhum lead novo encontrado.")
                    
            except Exception as e:
                print(f"[INBOUND] Erro na query Salesforce: {e}")
                
            # Aguarda 60 segundos antes da próxima busca
            time.sleep(60)
            
        except Exception as e:
            print(f"[INBOUND] Erro no loop de fetch: {e}")
            time.sleep(60)

def _monitor_loop():
    """Loop principal de monitoramento (Consumidor)"""
    print(f"[INBOUND] Monitorando arquivo: {CSV_PATH}")
    
    while True:
        try:
            if CSV_PATH.exists():
                processed_ids = _load_processed_leads()
                retry_state = _load_retry_state()
                retry_state_changed = False
                now = datetime.utcnow()
                if _is_circuit_open(now) and _circuit_open_until is not None:
                    print(
                        f"[INBOUND] Circuit breaker ativo ate {_circuit_open_until.isoformat()}. "
                        "Envios pausados temporariamente."
                    )
                
                # Lê o CSV
                new_leads = []
                try:
                    with open(CSV_PATH, "r", encoding="utf-8") as f:
                        reader = csv.DictReader(f)
                        for row in reader:
                            # Normaliza chaves para minúsculo
                            row_norm = {k.lower(): v for k, v in row.items()}
                            
                            lead_id = row_norm.get("id")
                            falado = str(row_norm.get("falado") or "0").strip()
                            # Prioriza o estado do CSV:
                            # - Falado=0: precisa tentar/retentar envio (mesmo se legacy processed tiver o ID)
                            # - Falado=1: ignora (já abordado)
                            if lead_id and falado != "1":
                                new_leads.append(row_norm)
                except Exception as e:
                    print(f"[INBOUND] Erro ao ler CSV: {e}")
                
                # Processa novos leads
                handled_phones_in_cycle: Set[str] = set()
                for lead in new_leads:
                    lead_id = lead.get("id")
                    if not lead_id:
                        continue
                    nome = lead.get("nome") or "Cliente"
                    telefone = lead.get("telefone") or lead.get("phone")

                    if lead_id in processed_ids:
                        if _remove_retry_state_for_lead(lead_id, retry_state):
                            retry_state_changed = True
                        continue

                    now = datetime.utcnow()
                    if not _is_retry_due(lead_id, retry_state, now):
                        continue
                    
                    print(f"[INBOUND] Novo lead detectado no CSV: {lead_id} - {nome}")
                    
                    # Se não tem telefone no CSV, tenta buscar no Salesforce
                    if not telefone:
                        print(f"[INBOUND] Telefone não encontrado no CSV. Buscando no Salesforce...")
                        try:
                            sf_lead = crm.search_existing_lead_by_id(lead_id)
                            if sf_lead:
                                telefone = sf_lead.get("MobilePhone") or sf_lead.get("Phone")
                        except Exception as e:
                            print(f"[INBOUND] Erro ao buscar telefone no Salesforce: {e}")
                    
                    normalized_phone = _normalize_phone(telefone)
                    if not normalized_phone:
                        print(f"[INBOUND] Telefone inválido para o lead {lead_id}. Pulando envio.")
                        _mark_lead_as_spoken(lead_id)
                        _save_processed_lead(lead_id)
                        if _remove_retry_state_for_lead(lead_id, retry_state):
                            retry_state_changed = True
                        continue

                    if normalized_phone in handled_phones_in_cycle:
                        print(
                            f"[INBOUND] Lead duplicado por telefone {normalized_phone} no mesmo ciclo. Marcando como tratado."
                        )
                        _mark_lead_as_spoken(lead_id)
                        _save_processed_lead(lead_id)
                        if _remove_retry_state_for_lead(lead_id, retry_state):
                            retry_state_changed = True
                        continue
                    handled_phones_in_cycle.add(normalized_phone)

                    if not _is_allowed(normalized_phone):
                        continue

                    has_previous_conversation = contact_has_existing_conversation(normalized_phone)
                    if has_previous_conversation:
                        print(
                            f"[INBOUND] Telefone {normalized_phone} já possui conversa prévia. "
                            "Inbound não enviará mensagem automática."
                        )
                        _mark_lead_as_spoken(lead_id)
                        _save_processed_lead(lead_id)
                        if _remove_retry_state_for_lead(lead_id, retry_state):
                            retry_state_changed = True
                        continue

                    if _is_circuit_open(datetime.utcnow()):
                        if _circuit_open_until is not None:
                            current_entry = retry_state.get(lead_id, {}) if isinstance(retry_state.get(lead_id), dict) else {}
                            next_attempt_at = _parse_iso_datetime(current_entry.get("next_attempt_at"))
                            if next_attempt_at is None or next_attempt_at < _circuit_open_until:
                                current_entry["next_attempt_at"] = _circuit_open_until.isoformat()
                                retry_state[lead_id] = current_entry
                                retry_state_changed = True
                        continue
                    msg = f"Olá {nome}, tudo bem? Aqui é a Íris da Silicon. Recebi sua solicitação de contato. Como posso ajudar?"

                    if _salesforce_leads_by_contact is not None and _lock is not None:
                        with _lock:
                            clean_phone = normalized_phone.replace("@c.us", "")
                            _salesforce_leads_by_contact[clean_phone] = {
                                "id": lead_id,
                                "link": f"https://force.com/{lead_id}"
                            }
                            full_id = f"{clean_phone}@c.us"
                            _salesforce_leads_by_contact[full_id] = {
                                "id": lead_id,
                                "link": f"https://force.com/{lead_id}"
                            }
                            print(f"[INBOUND] Mapeado {clean_phone} -> Lead {lead_id}")

                    try:
                        print(f"[INBOUND] Enviando mensagem para {normalized_phone}...")
                        res = requests.post(WHATSAPP_API_URL, json={
                            "phone": normalized_phone,
                            "message": msg,
                            "manual_lock": False
                        }, timeout=10)

                        if res.status_code == 200:
                            print(f"[INBOUND] Mensagem enviada com sucesso para {nome}")
                            _mark_lead_as_spoken(lead_id)
                            _save_processed_lead(lead_id)
                            if _remove_retry_state_for_lead(lead_id, retry_state):
                                retry_state_changed = True
                            _register_transport_success()
                        elif 400 <= res.status_code < 500 and res.status_code != 429:
                            print(
                                f"[INBOUND] Falha permanente ao enviar para lead {lead_id} "
                                f"(HTTP {res.status_code}). Marcando como tratado."
                            )
                            _mark_lead_as_spoken(lead_id)
                            _save_processed_lead(lead_id)
                            if _remove_retry_state_for_lead(lead_id, retry_state):
                                retry_state_changed = True
                        else:
                            error_label = f"HTTP {res.status_code}: {str(res.text)[:200]}"
                            state_entry = _register_retry_failure(lead_id, retry_state, datetime.utcnow(), error_label)
                            retry_state_changed = True
                            print(
                                f"[INBOUND] Falha ao enviar mensagem para lead {lead_id}. "
                                f"Tentativa {state_entry['attempts']} reagendada para {state_entry['next_attempt_at']}."
                            )
                            if res.status_code >= 500:
                                _register_transport_failure(datetime.utcnow())
                    except requests.exceptions.RequestException as e:
                        state_entry = _register_retry_failure(lead_id, retry_state, datetime.utcnow(), str(e))
                        retry_state_changed = True
                        print(
                            f"[INBOUND] Erro de conexão com WhatsApp Bot: {e}. "
                            f"Tentativa {state_entry['attempts']} reagendada para {state_entry['next_attempt_at']}."
                        )
                        _register_transport_failure(datetime.utcnow())

                if retry_state_changed:
                    _save_retry_state(retry_state)
            
            # Aguarda antes da próxima verificação
            time.sleep(10)
            
        except Exception as e:
            print(f"[INBOUND] Erro no loop de monitoramento: {e}")
            time.sleep(10)
