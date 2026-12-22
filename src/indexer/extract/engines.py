"""Text extraction engines. MarkItDown for everything; Docling (optional) for PDF only."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from ..settings import Settings

Engine = Literal["markitdown", "docling", "pdfium"]


def choose_engine(ext: str, settings: Settings, free_ram_gb: float) -> Engine:
    if (ext.lower().lstrip(".") == "pdf" and settings.docling_enabled
            and free_ram_gb >= settings.docling_min_free_ram_gb):
        return "docling"
    return "markitdown"


def docling_available() -> bool:
    try:
        import docling  # noqa: F401
        return True
    except ImportError:
        return False


def convert(engine: Engine, path: Path, threads: int = 4) -> str:
    if engine == "docling":
        return _docling(path, threads)
    if engine == "pdfium":
        return _pdfium(path)
    from markitdown import MarkItDown
    return MarkItDown(enable_plugins=False).convert(str(path)).text_content or ""


def _pdfium(path: Path) -> str:
    """Plain text with PDFium: more tolerant than pdfminer with damaged or unusual PDFs (no tables)."""
    import pypdfium2 as pdfium
    pdf = pdfium.PdfDocument(str(path))
    try:
        pages = []
        for i in range(len(pdf)):
            page = pdf[i]
            pages.append(page.get_textpage().get_text_range().replace("\r\n", "\n").strip())
        return "\n\n".join(p for p in pages if p)
    finally:
        pdf.close()


def _docling(path: Path, threads: int) -> str:
    from docling.backend.pypdfium2_backend import PyPdfiumDocumentBackend
    from docling.datamodel.accelerator_options import AcceleratorDevice, AcceleratorOptions
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions()
    artifacts = os.environ.get("DOCLING_ARTIFACTS_PATH")
    if artifacts and Path(artifacts).exists() and any(Path(artifacts).iterdir()):
        opts.artifacts_path = artifacts
    opts.accelerator_options = AcceleratorOptions(num_threads=threads, device=AcceleratorDevice.CPU)
    opts.do_ocr = False
    opts.do_table_structure = True
    opts.generate_page_images = False
    opts.generate_picture_images = False
    conv = DocumentConverter(format_options={
        InputFormat.PDF: PdfFormatOption(pipeline_options=opts, backend=PyPdfiumDocumentBackend)})
    return conv.convert(str(path)).document.export_to_markdown()
