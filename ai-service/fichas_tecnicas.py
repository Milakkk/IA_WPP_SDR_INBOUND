"""
Módulo para buscar informações técnicas APENAS nas fichas técnicas.
Não usa informações do site ou outras fontes.
"""
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

try:
    import PyPDF2
except ImportError:
    PyPDF2 = None

ROOT = Path(__file__).resolve().parent.parent
FICHAS_TECNICAS_PATH = ROOT / "OLD" / "base de dados" / "fichas técnicas"

# Cache para fichas técnicas
_FICHAS_CACHE: List[Dict[str, Any]] = []
_FICHAS_CACHE_LOADED = False


def _extract_text_from_pdf(pdf_path: Path) -> str:
    """Extrai texto de um PDF usando PyPDF2."""
    if not PyPDF2:
        return ""
    
    try:
        text = ""
        with open(pdf_path, "rb") as f:
            pdf_reader = PyPDF2.PdfReader(f)
            for page in pdf_reader.pages:
                text += page.extract_text() + "\n"
        return text.strip()
    except Exception as e:
        print(f"[FICHAS_TECNICAS] [ERRO] Erro ao extrair texto de {pdf_path.name}: {e}")
        return ""


def _load_fichas_tecnicas() -> List[Dict[str, Any]]:
    """Carrega todas as fichas técnicas da pasta e extrai informações."""
    global _FICHAS_CACHE, _FICHAS_CACHE_LOADED
    
    if _FICHAS_CACHE_LOADED:
        return _FICHAS_CACHE
    
    fichas: List[Dict[str, Any]] = []
    
    if not FICHAS_TECNICAS_PATH.exists():
        print(f"[FICHAS_TECNICAS] [AVISO] Pasta não encontrada: {FICHAS_TECNICAS_PATH}")
        _FICHAS_CACHE = fichas
        _FICHAS_CACHE_LOADED = True
        return fichas
    
    # Processa apenas PDFs
    pdf_files = list(FICHAS_TECNICAS_PATH.glob("*.pdf"))
    
    print(f"[FICHAS_TECNICAS] [INFO] Encontrados {len(pdf_files)} arquivos PDF")
    
    for pdf_path in pdf_files:
        try:
            # Extrai nome do produto do nome do arquivo
            filename = pdf_path.stem  # Nome sem extensão
            # Remove sufixos comuns como " - datasheet", " - ficha técnica", etc
            product_name = re.sub(
                r'\s*-\s*(datasheet|ficha\s*técnica|ficha\s*tecnica|datasheet\.pdf)$',
                '',
                filename,
                flags=re.IGNORECASE
            )
            product_name = product_name.strip()
            
            # Extrai texto do PDF
            text = _extract_text_from_pdf(pdf_path)
            
            if text or product_name:
                ficha = {
                    "name": product_name,
                    "description": text[:500] if text else "",  # Primeiros 500 caracteres
                    "full_text": text,
                    "file_path": str(pdf_path),
                    "file_name": pdf_path.name,
                    "type": "ficha_tecnica",
                }
                fichas.append(ficha)
                print(f"[FICHAS_TECNICAS] [OK] Ficha carregada: {product_name} ({len(text)} caracteres)")
        except Exception as e:
            print(f"[FICHAS_TECNICAS] [ERRO] Erro ao processar {pdf_path.name}: {e}")
            continue
    
    _FICHAS_CACHE = fichas
    _FICHAS_CACHE_LOADED = True
    return fichas


def _safe_lower(s: Optional[str]) -> str:
    """Converte string para lowercase de forma segura."""
    return (s or "").strip().lower()


def query_fichas_tecnicas(query: str, top_k: int = 3) -> Dict[str, Any]:
    """
    Busca informações APENAS nas fichas técnicas.
    Não usa informações do site ou outras fontes.
    
    Args:
        query: Texto da busca
        top_k: Número máximo de resultados
        
    Returns:
        Dict com:
            - fichas_tecnicas_results: Lista de fichas técnicas encontradas
            - total_results: Número total de resultados
    """
    fichas = _load_fichas_tecnicas()
    
    if not fichas:
        return {
            "fichas_tecnicas_results": [],
            "total_results": 0
        }
    
    query_lower = _safe_lower(query)
    query_words = set(query_lower.split())
    
    # Busca por relevância simples (palavras-chave)
    scored_fichas = []
    for ficha in fichas:
        score = 0
        name = _safe_lower(ficha.get("name", ""))
        full_text = _safe_lower(ficha.get("full_text", ""))
        description = _safe_lower(ficha.get("description", ""))
        
        # Pontuação baseada em correspondências
        text_to_search = f"{name} {description} {full_text}"
        
        # Pontuação por palavra-chave encontrada
        for word in query_words:
            if word in name:
                score += 10  # Nome do produto tem peso maior
            if word in description:
                score += 5
            if word in full_text:
                score += 1
        
        # Pontuação por correspondência exata da query
        if query_lower in name:
            score += 20
        if query_lower in description:
            score += 10
        if query_lower in full_text:
            score += 5
        
        if score > 0:
            scored_fichas.append((score, ficha))
    
    # Ordena por score (maior primeiro)
    scored_fichas.sort(key=lambda x: x[0], reverse=True)
    
    # Retorna top_k resultados
    results = [ficha for _, ficha in scored_fichas[:top_k]]
    
    return {
        "fichas_tecnicas_results": results,
        "total_results": len(results)
    }


def get_product_info_from_fichas(query: str) -> Optional[str]:
    """
    Retorna informações de produto das fichas técnicas em formato de texto.
    Retorna None se não encontrar informações.
    """
    result = query_fichas_tecnicas(query, top_k=1)
    fichas = result.get("fichas_tecnicas_results", [])
    
    if not fichas:
        return None
    
    ficha = fichas[0]
    name = ficha.get("name", "")
    description = ficha.get("description", "") or ficha.get("full_text", "")[:300] or ""
    file_name = ficha.get("file_name", "")
    
    info = f"{name}: {description}".strip()
    if file_name:
        info = f"{info} (Ficha técnica: {file_name})".strip()
    
    return info if info else None
