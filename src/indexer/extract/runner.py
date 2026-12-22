"""Run an extraction in an isolated subprocess (timeout, crash/OOM containment, fallback)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psutil

from ..models import ExtractResult
from ..settings import Settings
from .engines import choose_engine, docling_available

_EXPLANATIONS = [
    (("pseof", "unexpected eof"),
     "PDF incomplet ou endommagé : le fichier s'arrête avant sa fin (copie interrompue, transfert incomplet). "
     "Ouvrez-le depuis le NAS : s'il est aussi illisible, remplacez-le par une copie saine."),
    (("password", "encrypt"), "Document protégé par mot de passe : impossible d'en extraire le texte."),
    (("data format error", "file not in pdf format", "eof marker", "no /root", "invalid pdf", "pdfsyntaxerror",
      "badzipfile", "file is not a zip", "corrupt"),
     "Fichier corrompu ou format invalide (le contenu ne correspond pas à l'extension)."),
    (("unsupportedformat", "not supported", "unsupported"), "Format non pris en charge par le moteur d'extraction."),
    (("memoryerror", "cannot allocate"), "Mémoire insuffisante pour traiter ce document."),
]


def explain(error: str) -> str:
    low = error.lower()
    for needles, text in _EXPLANATIONS:
        if any(n in low for n in needles):
            return f"{text} (détail : {error})"
    return error


def free_ram_gb() -> float:
    return psutil.virtual_memory().available / 1024 ** 3


def _run_worker(engine: str, path: Path, out: Path, settings: Settings) -> tuple[str | None, str | None]:
    """Returns (markdown, error)."""
    env = dict(os.environ, OMP_NUM_THREADS=str(settings.docling_threads), TMPDIR=str(out.parent))
    cmd = [sys.executable, "-m", "indexer.extract.worker", engine, str(path), str(out),
           str(settings.docling_threads)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, env=env,
                              timeout=settings.extract_timeout_s)
    except subprocess.TimeoutExpired:
        return None, f"Délai dépassé ({settings.extract_timeout_s:g} s)"
    if proc.returncode == 0:
        return out.read_text(encoding="utf-8"), None
    if proc.returncode in (-9, 137):
        return None, "Processus interrompu (mémoire insuffisante ?)"
    err = proc.stderr.strip()
    idx = err.rfind("ERROR:")
    msg = err[idx + len("ERROR:"):] if idx >= 0 else (err[-500:] or f"code retour {proc.returncode}")
    msg = " ".join(ln.strip(" -") for ln in msg.splitlines() if ln.strip())
    return None, explain(msg)


def extract(path: Path, settings: Settings, workdir: Path, free_ram_gb: float | None = None) -> ExtractResult:
    ext = path.suffix.lower().lstrip(".")
    ram = free_ram_gb if free_ram_gb is not None else globals()["free_ram_gb"]()
    engine = choose_engine(ext, settings, ram)
    if engine == "docling" and not docling_available():
        engine = "markitdown"
    out = Path(workdir) / "extract.md"
    md, err = _run_worker(engine, path, out, settings)
    if err is None:
        return ExtractResult(markdown=md, engine=engine)
    errors = [f"{'Docling' if engine == 'docling' else 'MarkItDown'} : {err}"]
    fallbacks = (["markitdown"] if engine == "docling" else []) + (["pdfium"] if ext == "pdf" else [])
    for fb in fallbacks:
        md2, err2 = _run_worker(fb, path, out, settings)
        if err2 is None:
            return ExtractResult(markdown=md2, engine=fb, fallback=True, error=None)
        errors.append(f"{'PDFium' if fb == 'pdfium' else 'MarkItDown'} : {err2}")
    if len(errors) == 1:
        return ExtractResult(markdown=None, engine=engine, error=err)
    return ExtractResult(markdown=None, engine=fallbacks[-1], fallback=True, error=" / ".join(errors))
