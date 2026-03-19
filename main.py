"""
Script principal para iniciar a Íris (AI Service + WhatsApp Bot)
"""
import subprocess
import time
import sys
import os
import json
import signal
import threading
from pathlib import Path

# Verifica se requests está instalado
try:
    import requests
except ImportError:
    print("[ERRO] Biblioteca 'requests' não está instalada.")
    print("   Execute: pip install requests")
    sys.exit(1)

# Cores para terminal (opcional)
class Colors:
    GREEN = '\033[92m'
    YELLOW = '\033[93m'
    RED = '\033[91m'
    BLUE = '\033[94m'
    RESET = '\033[0m'

def print_colored(text, color=Colors.RESET):
    """Imprime texto colorido (funciona no Windows 10+)"""
    try:
        # Tenta imprimir com cores
        print(f"{color}{text}{Colors.RESET}")
    except (UnicodeEncodeError, Exception):
        try:
            # Fallback: remove caracteres que o terminal não suporta
            if isinstance(text, str):
                # Substitui caracteres não-ascii por [?] se falhar
                clean_text = text.encode('ascii', errors='replace').decode('ascii')
                print(clean_text)
            else:
                print(str(text))
        except:
            # Silencia erro final para não derrubar o script
            pass

# Processos em background
ai_service_process = None
whatsapp_bot_process = None
ai_service_external = False

# Threads para ler logs
log_threads = []
RESTART_WINDOW_SECONDS = 600
MAX_RESTARTS_IN_WINDOW = 6
LOCK_FILE = Path(__file__).resolve().parent / ".iris_main.lock"
LOCK_ACQUIRED = False

def _pid_is_running(pid: int) -> bool:
    try:
        if pid <= 0:
            return False
        os.kill(pid, 0)
        return True
    except Exception:
        return False

def acquire_instance_lock() -> bool:
    """Evita múltiplas instâncias do launcher rodando ao mesmo tempo."""
    global LOCK_ACQUIRED
    current_pid = os.getpid()
    try:
        if LOCK_FILE.exists():
            raw = LOCK_FILE.read_text(encoding="utf-8").strip()
            old_pid = int(raw) if raw.isdigit() else 0
            if old_pid and old_pid != current_pid and _pid_is_running(old_pid):
                print_colored(
                    f"[ERRO] Já existe uma instância da Íris rodando (PID {old_pid}). "
                    "Finalize a instância antiga antes de iniciar outra.",
                    Colors.RED
                )
                return False
            # Lock antigo/stale
            try:
                LOCK_FILE.unlink(missing_ok=True)
            except Exception:
                pass

        LOCK_FILE.write_text(str(current_pid), encoding="utf-8")
        LOCK_ACQUIRED = True
        return True
    except Exception as e:
        print_colored(f"[ERRO] Falha ao criar lock de instância: {e}", Colors.RED)
        return False

def release_instance_lock():
    global LOCK_ACQUIRED
    if not LOCK_ACQUIRED:
        return
    try:
        if LOCK_FILE.exists():
            raw = LOCK_FILE.read_text(encoding="utf-8").strip()
            if raw == str(os.getpid()):
                LOCK_FILE.unlink(missing_ok=True)
    except Exception:
        pass
    LOCK_ACQUIRED = False

def _prune_restart_times(restart_times, now_ts):
    return [ts for ts in restart_times if (now_ts - ts) <= RESTART_WINDOW_SECONDS]

def _compute_restart_delay(restart_count):
    # Backoff progressivo: 5s, 10s, 20s, 40s, 60s...
    return min(60, 5 * (2 ** max(0, restart_count - 1)))

def read_stdout(process, prefix):
    """Lê stdout de um processo e exibe no terminal"""
    if process is None or process.stdout is None:
        return
    try:
        for line in iter(process.stdout.readline, ""):
            if line:
                line_str = line.rstrip()
                if "BOT_READY" in line_str:
                    print_colored("\n[OK] WHATSAPP CONECTADO E ÍRIS PRONTA!", Colors.GREEN)
                print_colored(f"[{prefix}] {line_str}", Colors.BLUE)
            else:
                if process.poll() is not None:
                    break
                time.sleep(0.1)
    except Exception as e:
        pass

def read_stderr(process, prefix):
    """Lê stderr de um processo e exibe no terminal"""
    if process is None or process.stderr is None:
        return
    try:
        for line in iter(process.stderr.readline, ""):
            if line:
                print_colored(f"[{prefix}] {line.rstrip()}", Colors.RED)
            else:
                if process.poll() is not None:
                    break
                time.sleep(0.1)
    except Exception as e:
        pass

def stop_existing_processes(port=8000):
    """Para processos Python e Node existentes e libera a porta especificada"""
    print_colored(f"\n[PARANDO] Parando processos existentes na porta {port}...", Colors.YELLOW)
    
    current_pid = os.getpid()
    
    if sys.platform != 'win32':
        # Linux implementation
        try:
            # Tenta fuser primeiro (mais comum para liberar portas)
            subprocess.run(["fuser", "-k", f"{port}/tcp"], capture_output=True, timeout=5)
            # Tenta pkill para python e node
            subprocess.run(["pkill", "-f", "uvicorn"], capture_output=True, timeout=5)
            subprocess.run(["pkill", "-f", "engine.js"], capture_output=True, timeout=5)
        except Exception as e:
            print_colored(f"[AVISO] Erro ao parar processos no Linux: {e}", Colors.YELLOW)
    else:
        # Windows implementation
        # PID do processo atual (main.py) - não matar este!
        
        # Mata processos que estão usando a porta especificada
        killed_pids = []
        max_port_kill_attempts = 3
        port_str = f":{port}"
        for attempt in range(max_port_kill_attempts):
            try:
                result = subprocess.run(
                    ["netstat", "-ano"],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                found_any = False
                for line in result.stdout.split('\n'):
                    if port_str in line and 'LISTENING' in line:
                        parts = line.split()
                        if len(parts) >= 5:
                            pid = parts[-1]
                            if pid.isdigit() and int(pid) != current_pid:
                                found_any = True
                                try:
                                    # Tenta matar o processo e seus filhos
                                    subprocess.run(
                                        ["taskkill", "/F", "/PID", pid, "/T"],
                                        capture_output=True,
                                        timeout=5,
                                        stderr=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL
                                    )
                                    killed_pids.append(pid)
                                    print_colored(f"[OK] Processo na porta {port} (PID {pid}) finalizado (tentativa {attempt + 1}/{max_port_kill_attempts})", Colors.GREEN)
                                except:
                                    pass
                
                if not found_any:
                    break  # Não há mais processos na porta especificada
                
                # Aguarda antes de tentar novamente
                if attempt < max_port_kill_attempts - 1:
                    time.sleep(2)
            except Exception as e:
                print_colored(f"[AVISO] Erro ao verificar porta {port} (tentativa {attempt + 1}): {e}", Colors.YELLOW)
        
        # Mata processos Python, EXCETO o main.py atual
        try:
            result = subprocess.run(
                ["wmic", "process", "where", "name='python.exe'", "get", "ProcessId"],
                capture_output=True,
                text=True,
                timeout=5
            )
            for line in result.stdout.split('\n'):
                line = line.strip()
                if line.isdigit():
                    pid = int(line)
                    if pid != current_pid and str(pid) not in killed_pids:
                        try:
                            subprocess.run(
                                ["taskkill", "/F", "/PID", str(pid), "/T"],
                                capture_output=True,
                                timeout=5,
                                stderr=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL
                            )
                        except:
                            pass
        except:
            pass
        
        # Mata todos processos Node
        try:
            subprocess.run(
                ["taskkill", "/f", "/im", "node.exe", "/t"],
                capture_output=True,
                timeout=5,
                stderr=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL
            )
        except:
            pass
    
    # Aguarda para garantir que os processos foram finalizados e portas liberadas
    time.sleep(3)
    print_colored("[OK] Processos parados e portas liberadas", Colors.GREEN)

def cleanup_chrome_processes():
    """Limpa processos Chrome que podem estar bloqueando o Puppeteer"""
    try:
        print_colored("[CLEANUP] Verificando processos Chrome...", Colors.YELLOW)
        if sys.platform != 'win32':
            subprocess.run(["pkill", "-f", "chrome"], capture_output=True, timeout=5)
            print_colored("[CLEANUP] Tentativa de finalizar processos Chrome (pkill)", Colors.GREEN)
        else:
            result = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq chrome.exe"],
                capture_output=True,
                text=True,
                timeout=5
            )
            chrome_count = result.stdout.count('chrome.exe')
            if chrome_count > 0:
                print_colored(f"[CLEANUP] Encontrados {chrome_count} processos Chrome. Tentando finalizar...", Colors.YELLOW)
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/IM", "chrome.exe", "/T"],
                        capture_output=True,
                        timeout=10,
                        stderr=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL
                    )
                    time.sleep(2)
                    print_colored("[CLEANUP] Processos Chrome finalizados", Colors.GREEN)
                except:
                    print_colored("[CLEANUP] Alguns processos Chrome podem não ter sido finalizados", Colors.YELLOW)
            else:
                print_colored("[CLEANUP] Nenhum processo Chrome encontrado", Colors.GREEN)
    except:
        pass

def load_config():
    """Carrega configuração do config.json"""
    config_path = Path(__file__).parent / "config.json"
    config = {}
    if config_path.exists():
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                config = json.load(f)
        except Exception as e:
            print_colored(f"[AVISO] Erro ao carregar config.json: {e}", Colors.YELLOW)
    
    # Porta padrão: 8000 (ou do config.json)
    ai_port = config.get("ai_service", {}).get("port", 8000)
    ai_url = config.get("ai_service", {}).get("url", f"http://127.0.0.1:{ai_port}")
    
    # Se a URL não tem porta explícita, extrai da URL ou usa a porta do config
    if ":" in ai_url and ai_url.split(":")[-1].isdigit():
        # URL já tem porta, extrai dela
        try:
            port_from_url = int(ai_url.split(":")[-1].split("/")[0])
            ai_port = port_from_url
        except:
            pass
    
    return {
        "ai_port": ai_port,
        "ai_url": ai_url
    }

def is_ai_service_reachable(config, timeout=1):
    """Verifica se o AI Service já está online usando a URL configurada."""
    try:
        response = requests.get(config["ai_url"], timeout=timeout)
        return response.status_code == 200
    except Exception:
        return False


def start_ai_service(config):
    """Inicia o AI Service em background"""
    global ai_service_process, log_threads, ai_service_external
    
    print_colored("\n[INICIANDO] Iniciando AI Service...", Colors.BLUE)
    print_colored(f"[URL] URL: {config['ai_url']}", Colors.BLUE)
    
    # Inicia o servidor em background (sem abrir nova janela)
    # Caminho para o diretório raiz (IA_SDR)
    root_dir = Path(__file__).parent
    ai_service_dir = root_dir / "ai-service"
    
    # Tenta usar o venv criado na raiz
    python_bin = "python" if sys.platform == 'win32' else "python3"
    venv_name = "venv"
    scripts_dir = "Scripts" if sys.platform == 'win32' else "bin"
    python_exe = "python.exe" if sys.platform == 'win32' else "python3"
    
    venv_python = root_dir / venv_name / scripts_dir / python_exe
    if not venv_python.exists():
        # Fallback para o comportamento original (procurar dentro do service_dir)
        venv_python = ai_service_dir / "venv3" / "Scripts" / "python.exe"
        if not venv_python.exists():
            for vn in ["venv", "venv2", ".venv"]:
                alt_venv = ai_service_dir / vn / scripts_dir / python_exe
                if alt_venv.exists():
                    venv_python = alt_venv
                    break
            else:
                venv_python = sys.executable
    
    print_colored(f"[INFO] Usando Python: {venv_python}", Colors.BLUE)
    
    # Verifica se a porta já está em uso antes de iniciar
    import socket
    port_in_use = False
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        result = sock.connect_ex(('127.0.0.1', config['ai_port']))
        sock.close()
        if result == 0:
            port_in_use = True
            if is_ai_service_reachable(config):
                print_colored(f"[AVISO] Porta {config['ai_port']} está ocupada por um AI Service ativo. Pulando nova instância.", Colors.YELLOW)
                ai_service_process = None
                ai_service_external = True
                return True
            print_colored(f"[AVISO] Porta {config['ai_port']} já está em uso. Tentando finalizar processos...", Colors.YELLOW)
            stop_existing_processes(config['ai_port'])
            time.sleep(3)
            
            try:
                result_final = subprocess.run(
                    ["netstat", "-ano"],
                    capture_output=True,
                    text=True,
                    timeout=5
                )
                for line in result_final.stdout.splitlines():
                    if f":{config['ai_port']}" in line and 'LISTENING' in line:
                        parts = line.split()
                        if len(parts) >= 5:
                            pid = parts[-1]
                            if pid.isdigit() and int(pid) != os.getpid():
                                print_colored(f"[AVISO] Tentando matar processo {pid} manualmente...", Colors.YELLOW)
                                try:
                                    subprocess.run(
                                        ["taskkill", "/F", "/PID", pid, "/T"],
                                        capture_output=True,
                                        timeout=5
                                    )
                                    time.sleep(2)
                                except Exception as exc:
                                    print_colored(f"[AVISO] Falha ao matar PID {pid}: {exc}", Colors.YELLOW)
            except Exception as exc:
                print_colored(f"[AVISO] Falha ao verificar porta após tentativa de parada: {exc}", Colors.YELLOW)
    except Exception as exc:
        print_colored(f"[AVISO] Não foi possível verificar porta {config['ai_port']}: {exc}", Colors.YELLOW)

    # Inicia o servidor em background (sem abrir nova janela)
    print_colored(f"[DEBUG] Executando: {venv_python} -m uvicorn main:app", Colors.BLUE)
    try:
        ai_service_process = subprocess.Popen(
            [str(venv_python), "-m", "uvicorn", "main:app", 
             "--host", "127.0.0.1", "--port", str(config['ai_port']),
             "--log-level", "info"],
            cwd=str(ai_service_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            bufsize=1,
            universal_newlines=True,
            encoding='utf-8',
            errors='replace'
        )
        
        # Inicia threads para ler logs (stdout e stderr)
        stdout_thread = threading.Thread(
            target=read_stdout,
            args=(ai_service_process, "AI"),
            daemon=True
        )
        stderr_thread = threading.Thread(
            target=read_stderr,
            args=(ai_service_process, "AI"),
            daemon=True
        )
        stdout_thread.start()
        stderr_thread.start()
        log_threads.extend([stdout_thread, stderr_thread])

        # Se o processo morreu imediatamente mas a porta está respondendo,
        # considera AI externo ativo para evitar loop falso de auto-restart.
        time.sleep(0.8)
        if ai_service_process.poll() is not None and is_ai_service_reachable(config, timeout=1):
            exit_code = ai_service_process.poll()
            print_colored(
                f"[AVISO] Processo local do AI Service encerrou (código {exit_code}), "
                "mas já existe AI ativo na porta. Assumindo instância externa.",
                Colors.YELLOW
            )
            ai_service_process = None
            ai_service_external = True
            return True

        ai_service_external = False
        
        print_colored("[OK] AI Service iniciado em background", Colors.GREEN)
        print_colored("   Logs serão exibidos abaixo:", Colors.BLUE)
        return True
    except Exception as e:
        print_colored(f"[ERRO] Erro ao iniciar AI Service: {e}", Colors.RED)
        return False

def wait_for_ai_service(config, max_wait=30):
    """Aguarda o AI Service ficar online"""
    print_colored(f"\n[AGUARDANDO] Aguardando AI Service ficar online (até {max_wait}s)...", Colors.YELLOW)
    
    for i in range(max_wait):
        try:
            response = requests.get(config['ai_url'], timeout=2)
            if response.status_code == 200:
                print_colored(f"[OK] AI Service está online! (tentativa {i+1}/{max_wait})", Colors.GREEN)
                return True
        except:
            pass
        
        if i < max_wait - 1:
            print(f"   Tentativa {i+1}/{max_wait}...")
        time.sleep(1)
    
    print_colored(f"[ERRO] AI Service não iniciou a tempo", Colors.RED)
    return False


def start_whatsapp_bot():
    """Inicia o WhatsApp Bot em background"""
    global whatsapp_bot_process, log_threads
    
    print_colored("\n[INICIANDO] Iniciando WhatsApp Bot...", Colors.BLUE)
    
    # Limpa processos Chrome antes de iniciar
    cleanup_chrome_processes()
    
    # Caminho para o diretório whatsapp-bot
    root_dir = Path(__file__).parent
    whatsapp_bot_dir = root_dir / "whatsapp-bot"
    
    # Verifica se node está disponível
    node_cmd = "node"
    npm_cmd = "npm"
    
    # Tenta usar o node portátil se existir
    portable_node = root_dir / "node-js" / "bin" / "node"
    portable_npm = root_dir / "node-js" / "bin" / "npm"
    
    if portable_node.exists():
        node_cmd = str(portable_node)
        npm_cmd = str(portable_npm)
        # Adiciona ao PATH para que sub-processos do node encontrem o binário correto
        node_bin_dir = str(root_dir / "node-js" / "bin")
        os.environ["PATH"] = node_bin_dir + os.pathsep + os.environ.get("PATH", "")
        print_colored(f"[INFO] Usando Node portátil: {node_cmd}", Colors.BLUE)
    
    try:
        subprocess.run([node_cmd, "--version"], capture_output=True, timeout=2, check=True)
    except:
        print_colored(f"[ERRO] Node.js não encontrado ({node_cmd}). Instale Node.js ou verifique o caminho.", Colors.RED)
        return False
    
    # Inicia o bot em background (sem abrir nova janela)
    try:
        whatsapp_bot_process = subprocess.Popen(
            [node_cmd, "engine.js"],
            cwd=str(whatsapp_bot_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=1,
            universal_newlines=True,
            encoding='utf-8',
            errors='replace'
        )
        
        # Inicia threads para ler logs (stdout e stderr)
        stdout_thread = threading.Thread(
            target=read_stdout,
            args=(whatsapp_bot_process, "WPP"),
            daemon=True
        )
        stderr_thread = threading.Thread(
            target=read_stderr,
            args=(whatsapp_bot_process, "WPP"),
            daemon=True
        )
        stdout_thread.start()
        stderr_thread.start()
        log_threads.extend([stdout_thread, stderr_thread])
        
        print_colored("[OK] WhatsApp Bot iniciado em background", Colors.GREEN)
        print_colored("   Logs serão exibidos abaixo:", Colors.BLUE)
        return True
    except Exception as e:
        print_colored(f"[ERRO] Erro ao iniciar WhatsApp Bot: {e}", Colors.RED)
        return False

def print_status(config):
    """Imprime status final dos serviços"""
    print_colored("\n" + "="*60, Colors.BLUE)
    print_colored("[OK][OK][OK] ÍRIS REINICIADA E ONLINE [OK][OK][OK]", Colors.GREEN)
    print_colored("="*60, Colors.BLUE)
    print_colored("\n[OK] Serviços rodando:", Colors.GREEN)
    print_colored(f"[OK] AI Service: {config['ai_url']}", Colors.GREEN)
    print_colored("[OK] WhatsApp Bot: Conectando ao WhatsApp...", Colors.GREEN)
    print_colored("\n[OK] Ambos os serviços estão rodando em background.", Colors.GREEN)
    print_colored("[OK] Aguarde o sinal de pronto do WhatsApp Bot abaixo.", Colors.YELLOW)
    print_colored("="*60, Colors.BLUE)

def cleanup():
    """Limpa processos ao sair"""
    global ai_service_process, whatsapp_bot_process
    
    print_colored("\n\n[PARANDO] Parando serviços...", Colors.YELLOW)
    
    if ai_service_process:
        try:
            ai_service_process.terminate()
            ai_service_process.wait(timeout=5)
        except:
            try:
                ai_service_process.kill()
            except:
                pass
    
    if whatsapp_bot_process:
        try:
            whatsapp_bot_process.terminate()
            whatsapp_bot_process.wait(timeout=5)
        except:
            try:
                whatsapp_bot_process.kill()
            except:
                pass
    
    release_instance_lock()
    print_colored("[OK] Serviços parados", Colors.GREEN)

def signal_handler(sig, frame):
    """Handler para Ctrl+C"""
    cleanup()
    sys.exit(0)

def main():
    """Função principal"""
    global ai_service_process, whatsapp_bot_process, ai_service_external
    if not acquire_instance_lock():
        return

    # Registra handler para Ctrl+C
    signal.signal(signal.SIGINT, signal_handler)
    if sys.platform == 'win32':
        signal.signal(signal.SIGBREAK, signal_handler)
    
    print_colored("="*60, Colors.BLUE)
    print_colored("[INICIANDO] INICIANDO A ÍRIS", Colors.BLUE)
    print_colored("="*60, Colors.BLUE)
    
    # Carrega configuração
    config = load_config()
    
    # Para processos existentes na porta configurada
    stop_existing_processes(config['ai_port'])
    
    # Inicia AI Service
    if not start_ai_service(config):
        print_colored("\n[ERRO] Falha ao iniciar AI Service. Abortando.", Colors.RED)
        return
    
    # Aguarda AI Service ficar online
    if not wait_for_ai_service(config):
        print_colored("\n[ERRO] AI Service não ficou online a tempo. Abortando.", Colors.RED)
        cleanup()
        return
    
    # Aguarda um pouco antes de iniciar o WhatsApp Bot
    print_colored("\n[AGUARDANDO] Aguardando 3 segundos antes de iniciar WhatsApp Bot...", Colors.YELLOW)
    time.sleep(3)
    
    # Inicia WhatsApp Bot
    if not start_whatsapp_bot():
        print_colored("\n[AVISO] Falha ao iniciar WhatsApp Bot. AI Service continua rodando.", Colors.YELLOW)
    
    # Aguarda um pouco para estabilização
    time.sleep(2)
    
    # Mostra status final
    print_status(config)
    
    # Mantém o script rodando
    print_colored("\n[INFO] Pressione Ctrl+C para parar os serviços", Colors.YELLOW)
    ai_restart_times = []
    wpp_restart_times = []
    try:
        while True:
            time.sleep(5)  # Verifica a cada 5 segundos ao invés de 1 segundo
            now_ts = time.time()

            # Auto-restart do AI Service
            if ai_service_process and ai_service_process.poll() is not None:
                exit_code = ai_service_process.poll()
                if is_ai_service_reachable(config, timeout=1):
                    print_colored(
                        f"[INFO] AI Service local encerrou (código {exit_code}), mas a porta {config['ai_port']} segue online.",
                        Colors.BLUE
                    )
                    ai_service_process = None
                    ai_service_external = True
                    continue
                print_colored(f"\n[AVISO] AI Service parou inesperadamente (código de saída: {exit_code})", Colors.YELLOW)
                ai_restart_times = _prune_restart_times(ai_restart_times, now_ts)
                if len(ai_restart_times) >= MAX_RESTARTS_IN_WINDOW:
                    print_colored("[ERRO] Limite de reinícios do AI Service atingido (6 em 10 min).", Colors.RED)
                    continue

                ai_restart_times.append(now_ts)
                delay_seconds = _compute_restart_delay(len(ai_restart_times))
                print_colored(f"[AUTO-RECOVER] Reiniciando AI Service em {delay_seconds}s...", Colors.YELLOW)
                time.sleep(delay_seconds)
                if start_ai_service(config) and wait_for_ai_service(config, max_wait=45):
                    print_colored("[OK] AI Service reiniciado automaticamente.", Colors.GREEN)
                else:
                    print_colored("[ERRO] Falha ao reiniciar AI Service automaticamente.", Colors.RED)

            # Se estamos usando AI externo e ele cair, tenta assumir.
            if ai_service_process is None and ai_service_external and not is_ai_service_reachable(config, timeout=1):
                print_colored("[AUTO-RECOVER] AI externo indisponível. Tentando subir instância local...", Colors.YELLOW)
                if start_ai_service(config) and wait_for_ai_service(config, max_wait=45):
                    print_colored("[OK] AI Service local assumiu com sucesso.", Colors.GREEN)
                    ai_service_external = False
                else:
                    print_colored("[ERRO] Falha ao assumir AI Service localmente.", Colors.RED)

            # Auto-restart do WhatsApp Bot
            if whatsapp_bot_process and whatsapp_bot_process.poll() is not None:
                exit_code = whatsapp_bot_process.poll()
                print_colored(f"\n[AVISO] WhatsApp Bot parou inesperadamente (código de saída: {exit_code})", Colors.YELLOW)
                wpp_restart_times = _prune_restart_times(wpp_restart_times, now_ts)
                if len(wpp_restart_times) >= MAX_RESTARTS_IN_WINDOW:
                    print_colored("[ERRO] Limite de reinícios do WhatsApp Bot atingido (6 em 10 min).", Colors.RED)
                    continue

                # Se AI estiver fora, tenta recuperar antes do WhatsApp
                if ai_service_process is None or ai_service_process.poll() is not None:
                    print_colored("[AUTO-RECOVER] AI Service não está rodando. Tentando recuperar antes do WhatsApp Bot...", Colors.YELLOW)
                    ai_restart_times = _prune_restart_times(ai_restart_times, now_ts)
                    if len(ai_restart_times) < MAX_RESTARTS_IN_WINDOW:
                        ai_restart_times.append(now_ts)
                        ai_delay = _compute_restart_delay(len(ai_restart_times))
                        time.sleep(ai_delay)
                        start_ai_service(config)
                        wait_for_ai_service(config, max_wait=45)

                wpp_restart_times.append(now_ts)
                delay_seconds = _compute_restart_delay(len(wpp_restart_times))
                print_colored(f"[AUTO-RECOVER] Reiniciando WhatsApp Bot em {delay_seconds}s...", Colors.YELLOW)
                time.sleep(delay_seconds)
                if start_whatsapp_bot():
                    print_colored("[OK] WhatsApp Bot reiniciado automaticamente.", Colors.GREEN)
                else:
                    print_colored("[ERRO] Falha ao reiniciar WhatsApp Bot automaticamente.", Colors.RED)
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()

if __name__ == "__main__":
    main()
