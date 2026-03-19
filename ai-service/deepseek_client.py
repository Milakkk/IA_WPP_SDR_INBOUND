"""
Cliente para integracao com DeepSeek API
"""
import os
import json
import time
from typing import List, Dict, Optional
import requests
from dotenv import load_dotenv
from pathlib import Path


def _load_env_with_fallback() -> None:
    """Carrega .env tentando layouts diferentes do projeto."""
    here = Path(__file__).resolve()
    candidates = [
        Path.cwd() / ".env",
        here.parents[1] / ".env",
        here.parents[2] / ".env",
    ]
    for candidate in candidates:
        try:
            if candidate.exists():
                load_dotenv(dotenv_path=str(candidate), override=False)
                return
        except Exception:
            continue
    load_dotenv(override=False)


def _runtime_settings() -> Dict[str, str]:
    """Le configuracoes em runtime para evitar cache no import."""
    return {
        "api_url": os.getenv("DEEPSEEK_API_URL", "https://api.deepseek.com"),
        "api_key": os.getenv("DEEPSEEK_API_KEY") or "",
        "model": os.getenv("DEEPSEEK_MODEL", "deepseek-chat"),
    }


_load_env_with_fallback()


def safe_print(*args, **kwargs):
    """Imprime texto tratando erros de encoding Unicode no Windows"""
    try:
        print(*args, **kwargs)
    except UnicodeEncodeError:
        import re
        text = ' '.join(str(arg) for arg in args)
        text = re.sub(r'[^\x00-\x7F]+', '[?]', text)
        print(text, **kwargs)


def chat_completion(
    messages: List[Dict[str, str]],
    temperature: float = 0.2,
    max_tokens: Optional[int] = 512,
    top_p: float = 0.9,
    stream: bool = True,
    timeout: int = 60
) -> str:
    """
    Envia mensagens para DeepSeek API e retorna a resposta.
    """
    settings = _runtime_settings()
    api_url = settings["api_url"]
    api_key = settings["api_key"]
    model = settings["model"]

    if not api_key:
        error_msg = "DEEPSEEK_API_KEY nao configurada no .env"
        safe_print(f"[DEEPSEEK] [ERRO] ERRO: {error_msg}")
        raise ValueError(error_msg)

    if len(api_key) < 10:
        error_msg = f"DEEPSEEK_API_KEY parece invalida (muito curta: {len(api_key)} caracteres)"
        safe_print(f"[DEEPSEEK] [ERRO] ERRO: {error_msg}")
        raise ValueError(error_msg)

    url = f"{api_url}/v1/chat/completions"

    safe_print("[DEEPSEEK] Configuracao:")
    safe_print(f"[DEEPSEEK]   URL: {url}")
    safe_print(f"[DEEPSEEK]   Model: {model}")
    safe_print(f"[DEEPSEEK]   API Key: {'*' * 10 + api_key[-4:] if api_key else 'NAO CONFIGURADA'}")
    safe_print(f"[DEEPSEEK]   Stream: {stream}")
    safe_print(f"[DEEPSEEK]   Messages count: {len(messages)}")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}"
    }

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "top_p": top_p,
        "stream": stream
    }

    max_retries = 3
    retry_delay = 2

    for attempt in range(max_retries):
        try:
            safe_print(f"[DEEPSEEK] Enviando requisicao (tentativa {attempt + 1}/{max_retries})...")

            if stream:
                response = requests.post(url, json=payload, headers=headers, timeout=timeout, stream=True)
                response.raise_for_status()

                full_reply = ""
                for line in response.iter_lines():
                    if line:
                        line_str = line.decode('utf-8')
                        if line_str.startswith('data: '):
                            data_str = line_str[6:]
                            if data_str.strip() == '[DONE]':
                                break
                            try:
                                data = json.loads(data_str)
                                delta = data.get("choices", [{}])[0].get("delta", {})
                                content = delta.get("content", "")
                                if content:
                                    full_reply += content
                            except json.JSONDecodeError:
                                continue

                if full_reply:
                    safe_print(f"[DEEPSEEK] Resposta recebida via stream ({len(full_reply)} caracteres)")
                    return full_reply.strip()
                safe_print("[DEEPSEEK] Resposta vazia do stream")
                return ""

            response = requests.post(url, json=payload, headers=headers, timeout=timeout)
            response.raise_for_status()

            data = response.json()
            reply = data.get("choices", [{}])[0].get("message", {}).get("content", "")

            if reply:
                safe_print(f"[DEEPSEEK] Resposta recebida ({len(reply)} caracteres)")
                return reply.strip()
            safe_print(f"[DEEPSEEK] Resposta vazia: {data}")
            return ""

        except requests.exceptions.Timeout:
            safe_print(f"[DEEPSEEK] Timeout na tentativa {attempt + 1}")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                retry_delay *= 2
            else:
                raise

        except requests.exceptions.RequestException as e:
            safe_print(f"[DEEPSEEK] Erro na requisicao (tentativa {attempt + 1}): {e}")
            if hasattr(e, 'response') and e.response is not None:
                try:
                    error_detail = e.response.json()
                    safe_print(f"[DEEPSEEK] Detalhes do erro: {error_detail}")
                except Exception:
                    safe_print(f"[DEEPSEEK] Status code: {e.response.status_code}")
                    safe_print(f"[DEEPSEEK] Response text: {e.response.text[:500]}")
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                retry_delay *= 2
            else:
                raise

        except Exception as e:
            safe_print(f"[DEEPSEEK] Erro inesperado (tentativa {attempt + 1}): {type(e).__name__}: {e}")
            import traceback
            traceback.print_exc()
            if attempt < max_retries - 1:
                time.sleep(retry_delay)
                retry_delay *= 2
            else:
                raise

    return ""
