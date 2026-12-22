import docx
import httpx
import pytest

from indexer.extract.engines import choose_engine
from indexer.extract.runner import explain, extract
from indexer.quota import QuotaExceeded, TempWorkspace
from indexer.settings import Settings

GB = 1024 ** 3


# ---------- quota ----------

def test_check_fits(tmp_path):
    ws = TempWorkspace(tmp_path / "tmp", 1)
    ws.check_fits(GB - 1)
    with pytest.raises(QuotaExceeded, match="quota temporaire de 1 Go"):
        ws.check_fits(2 * GB)


def test_job_dir_is_removed(tmp_path):
    ws = TempWorkspace(tmp_path / "tmp", 1)
    with ws.job_dir() as d:
        (d / "f").write_bytes(b"abc")
        assert ws.usage_bytes() == 3
    assert not d.exists()
    assert ws.usage_bytes() == 0


def test_download_over_quota_aborts(tmp_path):
    chunk = b"x" * 1000

    def handler(request):
        return httpx.Response(200, content=chunk * 3)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    ws = TempWorkspace(tmp_path / "tmp", 1)
    ws.quota_bytes = 2500
    dest = ws.root / "dl.bin"
    with pytest.raises(QuotaExceeded):
        ws.download(client, "https://ex.com/f", dest)
    assert not dest.exists()
    ws.quota_bytes = 10_000
    ws.download(client, "https://ex.com/f", dest)
    assert dest.stat().st_size == 3000


# ---------- engines ----------

@pytest.mark.parametrize("ext,enabled,ram,expected", [
    ("pdf", True, 8.0, "docling"),
    ("pdf", True, 2.0, "markitdown"),
    ("pdf", False, 32.0, "markitdown"),
    ("docx", True, 32.0, "markitdown"),
    ("pptx", True, 32.0, "markitdown"),
])
def test_choose_engine(ext, enabled, ram, expected):
    s = Settings(docling_enabled=enabled, docling_min_free_ram_gb=4)
    assert choose_engine(ext, s, ram) == expected


# ---------- extraction (subprocess) ----------

def _docx(path):
    d = docx.Document()
    d.add_heading("Résultats annuels", 1)
    d.add_paragraph("Le chiffre d'affaires progresse de 12 %.")
    d.save(path)
    return path


def test_extract_docx(tmp_path):
    f = _docx(tmp_path / "a.docx")
    r = extract(f, Settings(), tmp_path)
    assert r.error is None, r.error
    assert r.engine == "markitdown"
    assert "chiffre d'affaires" in r.markdown


def test_extract_corrupted_pdf_reports_error(tmp_path):
    f = tmp_path / "bad.pdf"
    f.write_bytes(b"%PDF-1.4\n1 0 obj <<\x00\xff garbage" * 50)
    r = extract(f, Settings(), tmp_path)
    assert r.markdown is None or r.markdown.strip() == ""
    if r.markdown is None:
        assert r.error


def test_extract_timeout(tmp_path):
    f = _docx(tmp_path / "a.docx")
    r = extract(f, Settings(extract_timeout_s=0.01), tmp_path)
    assert r.markdown is None
    assert r.error.startswith("Délai dépassé")


def test_docling_failure_falls_back(tmp_path, monkeypatch):
    f = _docx(tmp_path / "a.docx").rename(tmp_path / "a.pdf")  # not really a pdf
    import indexer.extract.runner as runner
    calls = []
    real = runner._run_worker

    def fake(engine, path, out, settings):
        calls.append(engine)
        if engine == "docling":
            return None, "ERROR: RuntimeError: boom"
        return real(engine, path, out, settings)

    monkeypatch.setattr(runner, "_run_worker", fake)
    monkeypatch.setattr(runner, "docling_available", lambda: True)
    r = extract(f, Settings(docling_enabled=True, docling_min_free_ram_gb=0), tmp_path, free_ram_gb=64)
    assert calls == ["docling", "markitdown"]
    assert r.fallback is True
    assert r.engine == "markitdown"


def test_explain():
    assert "mot de passe" in explain("PdfiumError: Incorrect password error")
    assert "corrompu" in explain("PdfiumError: Data format error")
    assert explain("whatever") == "whatever"


def test_multiline_worker_error_is_fully_explained(tmp_path):
    f = tmp_path / "bad.pdf"
    f.write_bytes(b"%PDF-1.4\n" + b"\x00\xff" * 500)
    r = extract(f, Settings(), tmp_path)
    assert r.markdown is None
    assert "corrompu" in r.error
    assert "No /Root object" in r.error


def test_truncated_pdf_is_explained():
    from indexer.extract.runner import explain
    msg = explain("FileConversionException: File conversion failed after 1 attempts: "
                  "PdfConverter threw PSEOF with message: Unexpected EOF")
    assert msg.startswith("PDF incomplet")


def test_pdf_falls_back_to_pdfium_when_markitdown_fails(tmp_path, monkeypatch):
    from indexer.extract import runner
    calls = []

    def fake_worker(engine, path, out, settings):
        calls.append(engine)
        if engine == "markitdown":
            return None, "AttributeError: 'NoneType' object has no attribute 'decode'"
        return "Texte récupéré", None
    monkeypatch.setattr(runner, "_run_worker", fake_worker)
    from indexer.settings import Settings
    p = tmp_path / "a.pdf"; p.write_bytes(b"%PDF")
    res = runner.extract(p, Settings(), tmp_path, free_ram_gb=8)
    assert calls == ["markitdown", "pdfium"] and res.markdown == "Texte récupéré" and res.fallback


def test_pdfium_engine_extracts_text(tmp_path):
    import pypdfium2 as pdfium
    from indexer.extract.engines import convert
    pdf = pdfium.PdfDocument.new()
    pdf.new_page(200, 200)
    pdf.save(tmp_path / "blank.pdf")
    assert convert("pdfium", tmp_path / "blank.pdf") == ""
