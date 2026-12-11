import pytest
from pydantic import ValidationError

from indexer import db
from indexer.models import SourceItem
from indexer.secrets import SecretBox
from indexer.settings import Settings, load_settings, save_settings


@pytest.fixture
def conn(tmp_path):
    return db.connect(tmp_path / "app.db")


def test_settings_defaults():
    s = Settings()
    assert s.temp_quota_gb == 1
    assert s.docling_enabled is False
    assert s.mode == "stop"
    assert "pdf" in s.extensions and "mp4" not in s.extensions


def test_quota_min_1():
    with pytest.raises(ValidationError):
        Settings(temp_quota_gb=0)


def test_settings_roundtrip(conn):
    s = Settings(mode="night", allowed_folder_names=["Communiqués"], temp_quota_gb=3)
    save_settings(conn, s)
    assert load_settings(conn) == s


def test_load_settings_empty_db_gives_defaults(conn):
    assert load_settings(conn) == Settings()


def test_secretbox_roundtrip(tmp_path):
    box = SecretBox(tmp_path / "secret.key")
    assert box.decrypt(box.encrypt("x")) == "x"
    assert box.encrypt("") == ""
    assert box.decrypt("") == ""
    # same key file → same box
    assert SecretBox(tmp_path / "secret.key").decrypt(box.encrypt("y")) == "y"
    assert (tmp_path / "secret.key").stat().st_mode & 0o077 == 0


def _item(version="1:1"):
    return SourceItem(source_id=1, key="a/b.pdf", title="b.pdf", location=r"\\NAS\a\b.pdf",
                      doc_type="PDF", size=10, version=version)


def test_upsert_document_detects_change(conn):
    doc_id, changed = db.upsert_document(conn, _item())
    assert changed
    db.set_status(conn, doc_id, "done", engine="markitdown")
    again, changed = db.upsert_document(conn, _item())
    assert again == doc_id and not changed
    assert db.get_document(conn, doc_id)["status"] == "done"
    _, changed = db.upsert_document(conn, _item("2:2"))
    assert changed
    assert db.get_document(conn, doc_id)["status"] == "pending"


def test_sources_and_events(conn):
    sid = db.save_source(conn, "nas", "clients", True, {"mount_path": "/nas/clients"})
    assert db.list_sources(conn, "nas")[0]["config"]["mount_path"] == "/nas/clients"
    db.save_source(conn, "nas", "clients", False, {"mount_path": "/x"}, source_id=sid)
    assert db.list_sources(conn)[0]["enabled"] is False
    db.log_event(conn, "error", "boom")
    assert db.list_events(conn)[0]["message"] == "boom"
    db.delete_source(conn, sid)
    assert db.list_sources(conn) == []
