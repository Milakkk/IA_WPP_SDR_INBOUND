"""
Sistema de análise de ações baseado na resposta do DeepSeek
"""
import json
import re
from typing import Dict, Any, List, Optional
import deepseek_client

def safe_print(*args, **kwargs):
    """Imprime texto tratando erros de encoding Unicode no Windows"""
    try:
        # Tenta imprimir normalmente
        print(*args, **kwargs)
    except UnicodeEncodeError:
        # Se falhar, remove ou substitui caracteres Unicode problemáticos
        import re
        text = ' '.join(str(arg) for arg in args)
        # Remove caracteres que não podem ser codificados em cp1252
        text = re.sub(r'[^\x00-\x7F]+', '[?]', text)
        print(text, **kwargs)

def analyze_actions(
    user_message: str,
    conversation_history: List[Dict[str, str]],
    contact_id: str
) -> Dict[str, Any]:
    """
    Analisa a mensagem do usuário e detecta ações a serem executadas.
    
    Args:
        user_message: Mensagem do usuário (não a resposta do assistente)
        conversation_history: Histórico completo da conversa
        contact_id: ID do contato
    
    Returns:
        Dicionário com ações detectadas:
        {
            "needs_scheduling": bool,
            "scheduling_info": {"date": "...", "time": "...", "text": "..."},
            "needs_routing": bool,
            "no_meeting_wanted": bool,
            "needs_slack_notification": bool,
            "slack_message": "..."
        }
    """
    actions = {
        "needs_scheduling": False,
        "scheduling_info": {},
        "needs_routing": False,
        "no_meeting_wanted": False,
        "urgent_meeting": False,
        "confirmed_scheduling": False,
        "needs_reschedule": False,  # Cliente disse que não pode o horário
        "needs_slack_notification": False,
        "slack_message": ""
    }
    
    message_lower = user_message.lower()
    conversation_text = "\n".join([
        f"{msg['role'].upper()}: {msg['content']}"
        for msg in conversation_history[-5:]  # Últimas 5 mensagens para contexto
    ])
    
    safe_print(f"[ACTION_ANALYZER] Analisando mensagem: {user_message[:100]}...")
    safe_print(f"[ACTION_ANALYZER] Mensagem (lower): {message_lower[:100]}...")
    
    # Detecta se lead não quer reunião
    no_meeting_phrases = [
        "não preciso", "não preciso de reunião", "não quero reunião",
        "só quero orçamento", "só quero o orçamento", "apenas orçamento",
        "só orçamento", "não quero agendar", "não precisa agendar"
    ]
    
    if any(phrase in message_lower for phrase in no_meeting_phrases):
        actions["no_meeting_wanted"] = True
        actions["needs_slack_notification"] = True
    
    # Detecta reunião rápida/urgente
    urgent_phrases = [
        "rápido", "rapido", "urgente", "o quanto antes", "quanto antes",
        "hoje", "agora", "preciso urgente", "preciso rápido", "preciso rapido",
        "resposta rápida", "resposta rapida", "urgência", "urgencia"
    ]
    
    if any(phrase in message_lower for phrase in urgent_phrases):
        actions["urgent_meeting"] = True
        actions["needs_slack_notification"] = True
        safe_print(f"[ACTION_ANALYZER] [AVISO] Reunião URGENTE detectada!")
    
    # Detecta se cliente está DÚVIDA ou NÃO CONFIRMOU (não deve agendar)
    duvida_phrases = [
        "nem sei se posso", "não sei se posso", "vou verificar", "te dou um retorno",
        "deixa eu ver", "deixa eu verificar", "preciso verificar", "preciso checar",
        "não tenho certeza", "talvez", "pode ser que", "vou confirmar"
    ]
    
    # Detecta se cliente disse que NÃO PODE um horário específico (não deve agendar automaticamente)
    nao_pode_phrases = [
        "esse horario eu nao posso", "esse horário eu não posso", "esse horario não posso",
        "esse horário não posso", "não posso esse horário", "não posso esse horario",
        "não posso nesse horário", "não posso nesse horario", "não dá nesse horário",
        "não dá nesse horario", "não consigo nesse horário", "não consigo nesse horario",
        "esse horário não funciona", "esse horario não funciona", "não funciona esse horário",
        "não funciona esse horario", "não posso", "não dá", "não consigo"
    ]
    
    if any(phrase in message_lower for phrase in duvida_phrases):
        actions["confirmed_scheduling"] = False
        safe_print(f"[ACTION_ANALYZER] [AVISO] Cliente está em dúvida - NÃO confirmou agendamento")
    elif any(phrase in message_lower for phrase in nao_pode_phrases):
        actions["confirmed_scheduling"] = False
        actions["needs_reschedule"] = True  # Flag para indicar que precisa reagendar
        safe_print(f"[ACTION_ANALYZER] [AVISO] Cliente disse que NÃO PODE o horário - NÃO deve agendar automaticamente")
    
    weekday_match = re.search(r"\b(segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b", message_lower)
    period_match = re.search(r"\b(?:pela|na|de|à|a|na parte da)\s+(manhã|manha|tarde)\b", message_lower)
    explicit_time_match = re.search(r"\b(\d{1,2}:\d{2}|\d{1,2}\s*h|(?:às|as)\s*\d{1,2})\b", message_lower)

    # Detecta se cliente pediu para REAGENDAR ou MUDAR HORÁRIO
    reschedule_phrases = [
        "mais tarde", "outro horário", "outro horario", "outra hora", 
        "não pode ser", "não pode ser", "tem outro", "tem outra opção",
        "depois", "adiar", "mudar horário", "mudar horario", "ver outro",
        "mais próximo", "mais proximo", "mais perto", "para amanhã", "pra amanhã",
        "pra amanha", "para amanha", "tão longe", "tao longe", "muito longe"
    ]
    reschedule_question_patterns = [
        r"\bn[aã]o pode ser\b.*\bamanh[aã]\b",
        r"\bpor que\b.*\bt[aã]o longe\b",
        r"\bpq\b.*\bt[aã]o longe\b",
        r"\bpode ser\b.*\bamanh[aã]\b",
        r"\btem\b.*\bmais pr[oó]xim",
        r"\btem\b.*\bamanh[aã]\b",
    ]
    
    if any(phrase in message_lower for phrase in reschedule_phrases) or any(
        re.search(pattern, message_lower) for pattern in reschedule_question_patterns
    ):
        actions["needs_reschedule"] = True
        actions["needs_scheduling"] = True
        actions["confirmed_scheduling"] = False # Garante que não confirma o anterior
        safe_print(f"[ACTION_ANALYZER] [AVISO] Pedido de reagendamento/mudança detectado")

    # Detecta confirmação explícita (só se não estiver em dúvida E não for reagendamento)
    elif any(confirm in message_lower for confirm in ["confirmo", "confirmado", "pode ser", "tudo certo", "perfeito", "ótimo", "combina", "pode marcar", "marcado", "sim", "ok", "beleza", "funciona"]):
        # Mas verifica se não está negando antes
        if not any(neg in message_lower for neg in ["não", "nao", "nunca", "jamais"]):
            actions["confirmed_scheduling"] = True
            safe_print(f"[ACTION_ANALYZER] [OK] Confirmação de agendamento detectada!")
    
    # Verifica se precisa de agendamento
    scheduling_keywords = [
        "agendar", "marcar", "reunião", "reuniao", "horário", "horario", "hora", 
        "quando", "disponível", "disponivel", "call", "vídeo", "video", "zoom", "teams", 
        "meet", "google meet", "whatsapp call", "gostaria de uma reunião", "quero uma reunião",
        "preciso de uma reunião", "pode agendar", "agendar uma", "marcar uma", "reunião amanhã",
        "reunião pela tarde", "reunião pela manhã", "reunião segunda", "reunião terça"
    ]
    scheduling_patterns = [r"\b(?:às|as|\s)(\d{1,2}[h:]\d{0,2})\b", r"\b(?:dia|dia\s)(\d{1,2}(?:/|\\.)\d{1,2}(?:/|\\.)\d{2,4})\b", r"\b(?:segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b"]
    
    matching_keywords = [kw for kw in scheduling_keywords if kw in message_lower]
    matching_patterns = []
    for pattern in scheduling_patterns:
        if re.search(pattern, message_lower):
            matching_patterns.append(pattern)
    
    if matching_keywords or matching_patterns:
        safe_print(f"[ACTION_ANALYZER] [OK] Palavras-chave de agendamento encontradas: {matching_keywords}")
        if matching_patterns:
            safe_print(f"[ACTION_ANALYZER] [OK] Padrões de agendamento encontrados: {matching_patterns}")
        actions["needs_scheduling"] = True
    else:
        safe_print(f"[ACTION_ANALYZER] [ERRO] Nenhuma palavra-chave de agendamento encontrada")
        safe_print(f"[ACTION_ANALYZER] Mensagem completa (lower): {message_lower}")
    
    # Se detectou agendamento, extrai data/hora
    if actions["needs_scheduling"]:
        
        # Tenta extrair informações de data/hora da mensagem do usuário
        date_patterns = [
            r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b",
            r"\b(\d{1,2}\\.\d{1,2}\\.\d{2,4})\b",
            r"\b(\d{1,2}-\d{1,2}-\d{2,4})\b",
            r"\b(\d{1,2}/\d{1,2})\b",
            r"\b(\d{1,2}\\.\d{1,2})\b",
            r"\b(segunda|terça|terca|quarta|quinta|sexta|sábado|sabado|domingo)\b"
        ]
        
        for pattern in date_patterns:
            match = re.search(pattern, message_lower)
            if match:
                actions["scheduling_info"]["date"] = match.group(0)
                safe_print(f"[ACTION_ANALYZER] [OK] Data extraída: '{match.group(0)}' (pattern: {pattern})")
                break
        else:
            safe_print(f"[ACTION_ANALYZER] [AVISO] Nenhuma data encontrada nos padrões: {date_patterns}")
        
        # Tenta extrair hora
        time_patterns = [
            r"\b(\d{1,2}[h:]\d{0,2})\b",
            r"\b(\d{1,2}\s*[hH]\s*\d{0,2})\b",
            r"\b(às|as)\s*(\d{1,2})\b",
            r"\b(\d{1,2})\s*(horas|hora)\b"
        ]
        
        for pattern in time_patterns:
            match = re.search(pattern, message_lower)
            if match:
                actions["scheduling_info"]["time"] = match.group(0)
                safe_print(f"[ACTION_ANALYZER] [OK] Hora extraída: '{match.group(0)}' (pattern: {pattern})")
                break
        else:
            safe_print(f"[ACTION_ANALYZER] [AVISO] Nenhuma hora encontrada nos padrões: {time_patterns}")
        
        # Tenta extrair hora usando padrão alternativo (apenas números)
        hour_match = re.search(r"\b(\d{1,2})\b", message_lower)
        if hour_match and not actions["scheduling_info"].get("time"):
            hour = int(hour_match.group(1))
            if 0 <= hour <= 23:
                actions["scheduling_info"]["time"] = f"{hour:02d}:00"
                safe_print(f"[ACTION_ANALYZER] [OK] Hora extraída (padrão alternativo): '{hour_match.group(0)}'")
        
        # Heurística para períodos do dia (manhã/tarde) se nenhuma hora exata foi encontrada
        # Evita falso-positivo em frases como "mais tarde"
        if not actions["scheduling_info"].get("time") and period_match:
            period_word = (period_match.group(1) or "").lower()
            if period_word == "tarde":
                actions["scheduling_info"]["time"] = "14:00"
                print(f"[ACTION_ANALYZER] [OK] Período 'tarde' detectado, definindo horário padrão: 14:00")
            elif period_word in ["manhã", "manha"]:
                actions["scheduling_info"]["time"] = "09:00"
                print(f"[ACTION_ANALYZER] [OK] Período 'manhã' detectado, definindo horário padrão: 09:00")

        
        actions["scheduling_info"]["text"] = user_message
        print(f"[ACTION_ANALYZER] [INFO] Scheduling info final: {json.dumps(actions['scheduling_info'], ensure_ascii=False, indent=2)}")
    
    # Usa DeepSeek para análise mais precisa se necessário
    if actions["needs_scheduling"] or actions["no_meeting_wanted"]:
        analysis_prompt = f"""Analise a seguinte mensagem do USUÁRIO e determine as ações necessárias.

Mensagem do usuário:
{user_message}

Contexto da conversa:
{conversation_text}

Retorne APENAS um JSON válido com:
{{
    "needs_scheduling": true/false,
    "scheduling_date": "data mencionada ou null",
    "scheduling_time": "horário mencionado ou null",
    "no_meeting_wanted": true/false,
    "needs_slack": true/false
}}

JSON:"""
        
        messages = [
            {"role": "system", "content": "Você é um assistente que analisa intenções. Retorne APENAS JSON válido."},
            {"role": "user", "content": analysis_prompt}
        ]
        
        try:
            response = deepseek_client.chat_completion(messages, temperature=0.2, max_tokens=200)
            response = response.strip()
            
            # Remove markdown se houver
            if response.startswith("```"):
                lines = response.split("\n")
                response = "\n".join(lines[1:-1]) if len(lines) > 2 else response
            
            analysis = json.loads(response)
            
            # Atualiza ações com análise do DeepSeek
            if analysis.get("needs_scheduling"):
                actions["needs_scheduling"] = True
                if analysis.get("scheduling_date"):
                    actions["scheduling_info"]["date"] = analysis["scheduling_date"]
                if analysis.get("scheduling_time"):
                    actions["scheduling_info"]["time"] = analysis["scheduling_time"]
            
            if analysis.get("no_meeting_wanted"):
                actions["no_meeting_wanted"] = True
                actions["needs_slack_notification"] = True
            
        except Exception as e:
            safe_print(f"[ACTION] Erro na análise detalhada: {e}")
            # Mantém detecção básica
    
    # Heurística final para garantir horário válido (com números) se detectou 'manhã' ou 'tarde'
    # Isso corrige casos onde regex falhou ou DeepSeek retornou apenas texto (ex: "tarde")
    if actions["needs_scheduling"]:
        current_time = actions["scheduling_info"].get("time")
        if (not current_time or not any(c.isdigit() for c in current_time)) and period_match:
            period_word = (period_match.group(1) or "").lower()
            if period_word == "tarde":
                actions["scheduling_info"]["time"] = "14:00"
                safe_print(f"[ACTION_ANALYZER] [CORREÇÃO] Período 'tarde' detectado e horário inválido/ausente. Definindo: 14:00")
            elif period_word in ["manhã", "manha"]:
                actions["scheduling_info"]["time"] = "09:00"
                safe_print(f"[ACTION_ANALYZER] [CORREÇÃO] Período 'manhã' detectado e horário inválido/ausente. Definindo: 09:00")

    safe_print(f"[ACTION] Ações detectadas: {[k for k, v in actions.items() if v and k != 'scheduling_info']}")
    
    return actions
