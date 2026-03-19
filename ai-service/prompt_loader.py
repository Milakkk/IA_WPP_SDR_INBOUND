from pathlib import Path
from typing import List, Optional

DEFAULT_PROMPT_FILENAMES = ["behavior.txt", "knowledge.txt", "collection.txt"]


def _resolve_prompt_dir(directory: Optional[Path] = None) -> Path:
    base = directory or Path(__file__).resolve().parent / "prompts"
    return base


def load_prompts(directory: Optional[Path] = None, filenames: Optional[List[str]] = None) -> List[str]:
    """
    Carrega os prompts em sequência definida.

    Args:
        directory: Pasta customizada de prompts.
        filenames: Lista ordenada de arquivos a carregar.
    """
    base_dir = _resolve_prompt_dir(directory)
    if not base_dir.exists():
        raise FileNotFoundError(f"Pasta de prompts não encontrada: {base_dir}")

    ordered_filenames = filenames or DEFAULT_PROMPT_FILENAMES
    prompts: List[str] = []
    for filename in ordered_filenames:
        path = base_dir / filename
        if not path.exists():
            raise FileNotFoundError(f"Prompt ausente: {path}")
        content = path.read_text(encoding="utf-8").strip()
        prompts.append(content)
    return prompts
