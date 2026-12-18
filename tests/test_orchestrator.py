from datetime import datetime
from pathlib import Path

import docx
import httpx
import pytest

from indexer import db
from indexer.dest.local import LocalDestination
from indexer.models import ExtractResult
from indexer.orchestrator import Orchestrator, in_night_window, safe_relpath
from indexer.secrets import SecretBox
from indexer.settings import Settings, load_settings, save_settings

TEXT = "Contenu extrait suffisamment long pour passer le seuil minimal de caractères du nettoyage."


def fake_extractor(path, settings, workdir, free_ram_gb=None):
    if "broken" in Path(path).name:
        return ExtractResult(markdown=None, engine="markitdown", error="Fichier corrompu")
    if "scan" in Path(path).name:
        return ExtractResult(markdown="<!-- image -->", engine="markitdown")
    return ExtractResult(markdown=f"# {Path(path).name}\n\n{TEXT}", engine="markitdown")


@pytest.fixture
def env(tmp_path):
    nas = tmp_path / "nas" / "clients"
    data = tmp_path / "data"
    box = SecretBox(data / "secret.key")
    out = tmp_path / "out"
    orch = Orchestrator(data, box, destination_factory=lambda s: LocalDestination(out),
                        extractor=fake_extractor)
    conn = orch.conn
    save_settings(conn, Settings(allowed_folder_names=["Communiqués"], mode="continuous"))
    sid = db.save_source(conn, "nas", "clients", True, {
        "mount_path": str(nas), "display_prefix": r"\\NAS\clients", "policy": "whitelist", "depth": 2})
    return orch, conn, nas, out, sid


def put(nas: Path, rel: str, size: int = 100):
    p = nas / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * size)
    return p


def run_until_idle(orch, max_ticks=50):
    n = 0
    while orch.tick() and n < max_ticks:
        n += 1
    return n


def test_night_window():
    assert in_night_window(datetime(2026, 1, 1, 23, 0), "22:00", "06:00")
    assert in_night_window(datetime(2026, 1, 1, 5, 59), "22:00", "06:00")
    assert not in_night_window(datetime(2026, 1, 1, 12, 0), "22:00", "06:00")
    assert in_night_window(datetime(2026, 1, 1, 12, 0), "08:00", "18:00")
    assert not in_night_window(datetime(2026, 1, 1, 19, 0), "08:00", "18:00")


def test_safe_relpath():
    assert safe_relpath("clients", 'Client "A"/Comm*/a?.pdf') == "clients/Client _A_/Comm_/a_.pdf.docx"


def test_scan_and_process_publishes_docx_with_location(env):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/rapport.pdf")
    put(nas, "ClientA/Confidentiel/secret.pdf")
    run_until_idle(orch)
    published = list(out.rglob("*.docx"))
    assert [p.relative_to(out).as_posix() for p in published] == ["clients/ClientA/Communiqués/rapport.pdf.docx"]
    texts = [p.text for p in docx.Document(published[0]).paragraphs]
    assert r"Emplacement : \\NAS\clients\ClientA\Communiqués\rapport.pdf" in texts
    assert "Client : ClientA" in " ".join(texts)
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["status"] == "done" and doc["engine"] == "markitdown" and doc["chars"] > 50


def test_moved_to_confidential_is_deleted(env):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/rapport.pdf")
    put(nas, "ClientA/Communiqués/autre.pdf")
    run_until_idle(orch)
    assert (out / "clients/ClientA/Communiqués/rapport.pdf.docx").exists()
    (nas / "ClientA/Confidentiel").mkdir()
    (nas / "ClientA/Communiqués/rapport.pdf").rename(nas / "ClientA/Confidentiel/rapport.pdf")
    orch.request_scan()
    run_until_idle(orch)
    assert not (out / "clients/ClientA/Communiqués/rapport.pdf.docx").exists()
    assert (out / "clients/ClientA/Communiqués/autre.pdf.docx").exists()
    statuses = {r["key"]: r["status"] for r in conn.execute("SELECT key, status FROM documents")}
    assert statuses["ClientA/Communiqués/rapport.pdf"] == "deleted"


def test_disabled_source_is_unpublished(env):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/rapport.pdf")
    run_until_idle(orch)
    src = db.get_source(conn, sid)
    db.save_source(conn, "nas", "clients", False, src["config"], source_id=sid)
    orch.request_scan()
    run_until_idle(orch)
    assert list(out.rglob("*.docx")) == []


def test_unmounted_share_does_not_wipe(env):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/rapport.pdf")
    run_until_idle(orch)
    import shutil
    shutil.rmtree(nas)
    nas.mkdir()  # empty mount point, like an unmounted volume
    orch.request_scan()
    run_until_idle(orch)
    assert (out / "clients/ClientA/Communiqués/rapport.pdf.docx").exists()
    assert any("vide ou absent" in e["message"] for e in db.list_events(conn))


def test_benchmark_stops_after_batch(env):
    orch, conn, nas, out, sid = env
    for n in "abc":
        put(nas, f"ClientA/Communiqués/{n}.pdf", size=600 * 1024)
    s = load_settings(conn)
    save_settings(conn, s.model_copy(update={"mode": "benchmark", "benchmark_batch_mb": 1}))
    run_until_idle(orch)
    assert load_settings(conn).mode == "stop"
    assert db.status_counts(conn)["done"] == 2
    assert db.status_counts(conn)["pending"] == 1
    batch = conn.execute("SELECT * FROM batches").fetchone()
    assert batch["files"] == 2 and batch["bytes"] == 2 * 600 * 1024
    save_settings(conn, load_settings(conn).model_copy(update={"mode": "benchmark"}))
    run_until_idle(orch)
    assert db.status_counts(conn)["done"] == 3
    assert load_settings(conn).mode == "stop"


def test_stop_mode_does_nothing(env):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/a.pdf")
    save_settings(conn, load_settings(conn).model_copy(update={"mode": "stop"}))
    assert orch.tick() is False
    assert db.status_counts(conn)["done"] == 0


def test_oversize_skipped(env, monkeypatch):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/big.pdf", size=5000)
    import indexer.orchestrator as o
    monkeypatch.setattr(o, "GB", 1000)  # quota 1 "Go" = 1000 bytes for the test
    run_until_idle(orch)
    doc = conn.execute("SELECT * FROM documents").fetchone()
    assert doc["status"] == "skipped"
    assert "quota" in doc["error"]


def test_extract_error_and_empty_continue(env):
    orch, conn, nas, out, sid = env
    put(nas, "ClientA/Communiqués/broken.pdf")
    put(nas, "ClientA/Communiqués/scan.pdf")
    put(nas, "ClientA/Communiqués/ok.pdf")
    run_until_idle(orch)
    st = {r["key"].split("/")[-1]: (r["status"], r["error"]) for r in conn.execute("SELECT * FROM documents")}
    assert st["broken.pdf"] == ("error", "Fichier corrompu")
    assert st["scan.pdf"][0] == "empty" and "scan" in st["scan.pdf"][1]
    assert st["ok.pdf"][0] == "done"


def test_feed_source(env):
    orch, conn, nas, out, sid = env
    db.save_source(conn, "nas", "clients", False, db.get_source(conn, sid)["config"], source_id=sid)

    def handler(req):
        return httpx.Response(200, json=[{"id": 42, "title": "Résultats annuels", "content": f"<p>{TEXT}</p>",
                                          "url": "https://www.actusnews.com/fr/42", "company": "Acme",
                                          "date": "2026-11-02"}])

    orch.http = httpx.Client(transport=httpx.MockTransport(handler))
    db.save_source(conn, "feed", "actusnews", True, {"url": "https://api.actusnews.com/x", "auth_mode": "none"})
    orch.extractor = lambda p, s, w, free_ram_gb=None: ExtractResult(markdown=Path(p).read_text(), engine="markitdown")
    run_until_idle(orch)
    files = list(out.rglob("*.docx"))
    assert len(files) == 1 and files[0].parent.name == "actusnews"
    texts = [p.text for p in docx.Document(files[0]).paragraphs]
    assert "Emplacement : https://www.actusnews.com/fr/42" in texts


def test_benchmark_stops_after_file_count(env):
    orch, conn, nas, out, sid = env
    for n in "abcd":
        put(nas, f"ClientA/Communiqués/{n}.pdf", size=10)
    save_settings(conn, load_settings(conn).model_copy(
        update={"mode": "benchmark", "benchmark_batch_mb": 200, "benchmark_batch_files": 3}))
    run_until_idle(orch)
    assert load_settings(conn).mode == "stop"
    assert db.status_counts(conn)["done"] == 3 and db.status_counts(conn)["pending"] == 1


class BrokenDest:
    def put(self, relpath, path):
        raise RuntimeError("Échec accès au site SharePoint (HTTP 401) : General exception while processing")

    def delete(self, relpath):
        pass

    def test(self):
        return "x"


def test_destination_failure_pauses_instead_of_erroring_everything(tmp_path):
    nas = tmp_path / "nas" / "docs"
    box = SecretBox(tmp_path / "data" / "secret.key")
    orch = Orchestrator(tmp_path / "data", box, destination_factory=lambda s: BrokenDest(), extractor=fake_extractor)
    conn = orch.conn
    save_settings(conn, Settings(mode="continuous"))
    db.save_source(conn, "nas", "docs", True, {"mount_path": str(nas), "policy": "all"})
    for n in "abc":
        put(nas, f"{n}.pdf")
    run_until_idle(orch)
    assert load_settings(conn).mode == "stop"
    assert db.status_counts(conn)["pending"] == 3 and db.status_counts(conn)["error"] == 0
    assert any("pause" in e["message"] and "401" in e["message"] for e in db.list_events(conn, "error"))


class DownDest(BrokenDest):
    def put(self, relpath, file):
        e = RuntimeError("Échec envoi (HTTP 503) :")
        e.transient = True
        raise e


def test_transient_destination_failure_retries_later_without_stopping(tmp_path):
    nas = tmp_path / "nas" / "docs"
    box = SecretBox(tmp_path / "data" / "secret.key")
    dest = {"d": DownDest()}
    orch = Orchestrator(tmp_path / "data", box, destination_factory=lambda s: dest["d"], extractor=fake_extractor)
    conn = orch.conn
    save_settings(conn, Settings(mode="continuous"))
    db.save_source(conn, "nas", "docs", True, {"mount_path": str(nas), "policy": "all"})
    for n in "ab":
        put(nas, f"{n}.pdf")
    run_until_idle(orch)
    assert load_settings(conn).mode == "continuous"
    assert db.status_counts(conn)["pending"] == 2 and db.status_counts(conn).get("error", 0) == 0
    assert any("temporairement" in e["message"] for e in db.list_events(conn))
    assert orch.tick() is False  # waiting before the next attempt
    from indexer.dest.local import LocalDestination
    dest["d"] = LocalDestination(tmp_path / "out")
    orch._dest = None
    orch.state["dest_retry_at"] = 0  # retry delay elapsed
    run_until_idle(orch)
    assert db.status_counts(conn)["done"] == 2
