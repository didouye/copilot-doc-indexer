"""Regression tests for the final review findings."""
import os
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from indexer import db
from indexer.dest.local import LocalDestination
from indexer.models import ExtractResult
from indexer.orchestrator import Orchestrator
from indexer.secrets import SecretBox
from indexer.settings import Settings, load_settings, save_settings

TEXT = "Contenu extrait suffisamment long pour passer le seuil minimal de caractères du nettoyage."


def extractor(path, settings, workdir, free_ram_gb=None):
    return ExtractResult(markdown=f"# t\n\n{TEXT}", engine="markitdown")


@pytest.fixture
def env(tmp_path):
    nas = tmp_path / "nas"
    out = tmp_path / "out"
    orch = Orchestrator(tmp_path / "data", SecretBox(tmp_path / "data/k"),
                        destination_factory=lambda s: LocalDestination(out / s.sp_folder), extractor=extractor)
    save_settings(orch.conn, Settings(allowed_folder_names=["Public"], mode="continuous", sp_folder="A"))
    sid = db.save_source(orch.conn, "nas", "clients", True,
                         {"mount_path": str(nas), "display_prefix": "/p", "policy": "whitelist", "depth": 2})
    return orch, nas, out, sid


def put(nas, rel):
    p = nas / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * 10)


def idle(orch):
    for _ in range(50):
        if not orch.tick():
            break


# C1 — whitelist change applies before the next scan
def test_pending_doc_no_longer_allowed_is_not_published(env):
    orch, nas, out, sid = env
    put(nas, "C/Public/a.pdf")
    orch.scan()
    s = load_settings(orch.conn)
    save_settings(orch.conn, s.model_copy(update={"allowed_folder_names": ["Autre"]}))
    orch.state["last_scan"] = 10 ** 12  # no rescan
    idle(orch)
    assert list(out.rglob("*.docx")) == []
    assert db.status_counts(orch.conn)["deleted"] == 1


# C2 — unreadable sub-folder must not cause deletions
def test_unreadable_subfolder_does_not_unpublish(env):
    orch, nas, out, sid = env
    put(nas, "C/Public/a.pdf")
    put(nas, "D/Public/b.pdf")
    idle(orch)
    assert len(list(out.rglob("*.docx"))) == 2
    locked = nas / "C"
    os.chmod(locked, 0)
    try:
        orch.request_scan()
        idle(orch)
    finally:
        os.chmod(locked, 0o755)
    assert len(list(out.rglob("*.docx"))) == 2
    assert any("illisible" in e["message"] for e in db.list_events(orch.conn))


# C3 — destination change moves published documents
def test_destination_change_unpublishes_old_and_republishes(env):
    orch, nas, out, sid = env
    put(nas, "C/Public/a.pdf")
    idle(orch)
    assert (out / "A/clients/C/Public/a.pdf.docx").exists()
    s = load_settings(orch.conn)
    save_settings(orch.conn, s.model_copy(update={"sp_folder": "B"}))
    idle(orch)
    assert not (out / "A/clients/C/Public/a.pdf.docx").exists()
    assert (out / "B/clients/C/Public/a.pdf.docx").exists()


# I1 — empty feed answer must not wipe published communiqués
def test_empty_feed_does_not_unpublish(env):
    orch, nas, out, sid = env
    db.save_source(orch.conn, "nas", "clients", False, db.get_source(orch.conn, sid)["config"], source_id=sid)
    payload = {"items": [{"id": 1, "title": "CP", "content": f"<p>{TEXT}</p>", "url": "https://x/1"}]}
    orch.http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)))
    db.save_source(orch.conn, "feed", "news", True, {"url": "https://api/x", "auth_mode": "none", "items_path": "items"})
    idle(orch)
    assert len(list(out.rglob("*.docx"))) == 1
    payload = {"error": "quota"}
    orch.request_scan()
    idle(orch)
    assert len(list(out.rglob("*.docx"))) == 1


# I4 — failed delete must not spin on the same document
def test_failed_unpublish_sets_error_status(env, monkeypatch):
    orch, nas, out, sid = env
    put(nas, "C/Public/a.pdf")
    idle(orch)
    doc = dict(orch.conn.execute("SELECT * FROM documents").fetchone())

    class Broken:
        def delete(self, relpath):
            raise RuntimeError("SharePoint indisponible")

    monkeypatch.setattr(orch, "destination", lambda s: Broken())
    orch._unpublish(load_settings(orch.conn), doc)
    d = db.get_document(orch.conn, doc["id"])
    assert d["status"] == "error" and "SharePoint indisponible" in d["error"]


# re-graded — benchmark end must not overwrite settings changed meanwhile
def test_finish_batch_keeps_recent_settings(env):
    orch, nas, out, sid = env
    stale = load_settings(orch.conn).model_copy(update={"mode": "benchmark"})
    save_settings(orch.conn, stale.model_copy(update={"allowed_folder_names": ["Nouveau"]}))
    orch._finish_batch(stale)
    s = load_settings(orch.conn)
    assert s.mode == "stop" and s.allowed_folder_names == ["Nouveau"]


# re-graded — invalid timezone rejected
def test_invalid_timezone_rejected():
    with pytest.raises(ValidationError):
        Settings(timezone="Europe/Pariss")


# re-graded — extraction temp files stay inside the quota folder
def test_worker_tmpdir_is_job_dir(tmp_path, monkeypatch):
    import subprocess

    import indexer.extract.runner as runner
    seen = {}

    def fake_run(cmd, **kw):
        seen["env"] = kw["env"]
        return subprocess.CompletedProcess(cmd, 2, "", "ERROR: x")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    runner._run_worker("markitdown", Path("a.pdf"), tmp_path / "o.md", Settings())
    assert seen["env"]["TMPDIR"] == str(tmp_path)


def test_same_secret_reentered_does_not_republish(env):
    orch, nas, out, sid = env
    put(nas, "C/Public/a.pdf")
    idle(orch)
    s = load_settings(orch.conn)
    save_settings(orch.conn, s.model_copy(update={"sp_client_secret_enc": orch.box.encrypt("same")}))
    idle(orch)
    save_settings(orch.conn, load_settings(orch.conn).model_copy(
        update={"sp_client_secret_enc": orch.box.encrypt("same")}))
    orch.tick()
    assert db.status_counts(orch.conn)["done"] == 1
    assert not any("Destination modifiée" in e["message"] for e in db.list_events(orch.conn))
