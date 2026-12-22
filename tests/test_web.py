import pytest
from fastapi.testclient import TestClient

from indexer import db
from indexer.settings import load_settings
from indexer.web.app import create_app


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
    return create_app(tmp_path / "data", start_worker=False)


@pytest.fixture
def client(app):
    return TestClient(app)


@pytest.fixture
def logged(client):
    r = client.post("/setup", data={"password": "motdepasse1", "confirm": "motdepasse1"})
    assert r.status_code in (200, 303)
    client.post("/login", data={"password": "motdepasse1"})
    return client


def conn(app):
    return app.state.conn


def test_healthz_without_auth(client):
    assert client.get("/healthz").json()["status"] == "ok"


def test_redirects_to_setup_then_login(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup"
    client.post("/setup", data={"password": "motdepasse1", "confirm": "motdepasse1"})
    client.get("/logout")
    r = client.get("/", follow_redirects=False)
    assert r.headers["location"] == "/login"
    r = client.post("/login", data={"password": "mauvais"})
    assert "incorrect" in r.text


def test_env_admin_password(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "depuis-env")
    c = TestClient(create_app(tmp_path / "d2", start_worker=False))
    assert c.get("/", follow_redirects=False).headers["location"] == "/login"
    c.post("/login", data={"password": "depuis-env"})
    assert "Tableau de bord" in c.get("/").text


def test_dashboard_and_status(logged):
    assert "Tableau de bord" in logged.get("/").text
    assert "Mode" in logged.get("/partials/status").text


def test_config_rejects_quota_below_1(logged, app):
    r = logged.post("/config", data={"temp_quota_gb": "0", "destination": "local"})
    assert r.status_code == 400
    assert load_settings(conn(app)).temp_quota_gb == 1


def test_config_saves_lists_and_keeps_secret(logged, app):
    form = {"temp_quota_gb": "3", "allowed_folder_names": "Communiqués\nPresse\n\n",
            "extensions": "pdf\ndocx", "excludes": "**/@eaDir/**", "destination": "sharepoint",
            "sp_tenant_id": "T", "sp_client_id": "C", "sp_client_secret": "S3CRET",
            "sp_site_url": "https://x.sharepoint.com/sites/a", "sp_library": "Documents", "sp_folder": "Copilot",
            "docling_enabled": "on", "docling_min_free_ram_gb": "6", "docling_threads": "4",
            "extract_timeout_s": "600", "min_chars": "50", "benchmark_batch_mb": "100",
            "night_start": "21:00", "night_end": "07:00", "rescan_minutes": "30", "timezone": "Europe/Paris"}
    assert logged.post("/config", data=form).status_code in (200, 303)
    s = load_settings(conn(app))
    assert s.temp_quota_gb == 3 and s.allowed_folder_names == ["Communiqués", "Presse"]
    assert s.docling_enabled and s.night_start == "21:00"
    enc = s.sp_client_secret_enc
    assert enc and "S3CRET" not in enc
    assert app.state.box.decrypt(enc) == "S3CRET"
    form["sp_client_secret"] = ""
    del form["docling_enabled"]
    logged.post("/config", data=form)
    s = load_settings(conn(app))
    assert s.sp_client_secret_enc == enc
    assert not s.docling_enabled
    assert "S3CRET" not in logged.get("/config").text


def test_mode_switch(logged, app):
    logged.post("/mode", data={"mode": "benchmark", "benchmark_batch_mb": "50"})
    s = load_settings(conn(app))
    assert s.mode == "benchmark" and s.benchmark_batch_mb == 50


def test_nas_source_crud_and_preview(logged, app, tmp_path):
    root = tmp_path / "clients"
    (root / "ClientA/Communiqués").mkdir(parents=True)
    (root / "ClientA/Communiqués/a.pdf").write_bytes(b"x")
    (root / "ClientA/Confidentiel").mkdir()
    (root / "ClientA/Confidentiel/b.pdf").write_bytes(b"x")
    r = logged.post("/sources/new?kind=nas", data={
        "name": "clients", "enabled": "on", "mount_path": str(root), "display_prefix": r"\\NAS\clients",
        "policy": "whitelist", "depth": "2", "allowed_names": "Communiqués"}, follow_redirects=False)
    assert r.status_code == 303
    src = db.list_sources(conn(app))[0]
    assert src["config"]["allowed_names"] == ["Communiqués"]
    page = logged.get(f"/sources/{src['id']}/preview").text
    assert "ClientA/Communiqués/a.pdf" in page
    assert "Confidentiel" not in page


def test_feed_source_key_encrypted(logged, app):
    logged.post("/sources/new?kind=feed", data={
        "name": "actusnews", "enabled": "on", "url": "https://api.actusnews.com/x", "format": "json",
        "auth_mode": "header", "auth_name": "X-API-KEY", "api_key": "act_secret", "items_path": "",
        "f_id": "id", "f_title": "title", "f_date": "date", "f_body": "content", "f_url": "url",
        "f_company": "company", "limit": "100", "max_pages": "5"})
    src = db.list_sources(conn(app), "feed")[0]
    assert app.state.box.decrypt(src["config"]["api_key_enc"]) == "act_secret"
    assert "act_secret" not in logged.get(f"/sources/{src['id']}").text


def test_documents_and_retry(logged, app):
    from indexer.models import SourceItem
    c = conn(app)
    sid = db.save_source(c, "nas", "clients", True, {"mount_path": "/x"})
    did, _ = db.upsert_document(c, SourceItem(source_id=sid, key="a.pdf", title="a", location="/x/a.pdf",
                                              doc_type="PDF", size=1, version="1"))
    db.set_status(c, did, "error", error="Fichier corrompu")
    assert "Fichier corrompu" in logged.get("/documents?status=error").text
    assert "Fichier corrompu" in logged.get(f"/documents/{did}").text
    logged.post(f"/documents/{did}/retry")
    assert db.get_document(c, did)["status"] == "pending"


def test_retry_does_not_republish_deleted(logged, app):
    from indexer.models import SourceItem
    c = conn(app)
    sid = db.save_source(c, "nas", "clients", True, {"mount_path": "/x"})
    did, _ = db.upsert_document(c, SourceItem(source_id=sid, key="a.pdf", title="a", location="/x/a.pdf",
                                              doc_type="PDF", size=1, version="1"))
    db.set_status(c, did, "deleted")
    logged.post(f"/documents/{did}/retry")
    assert db.get_document(c, did)["status"] == "deleted"


def test_config_save_requests_scan(logged, app):
    app.state.orch._scan_requested = False
    logged.post("/config", data={"temp_quota_gb": "1", "destination": "local"})
    assert app.state.orch._scan_requested


def test_change_password(logged):
    r = logged.post("/password", data={"current": "motdepasse1", "password": "nouveau-mdp", "confirm": "nouveau-mdp"})
    assert "modifié" in r.text
    logged.get("/logout")
    assert "incorrect" in logged.post("/login", data={"password": "motdepasse1"}).text
    logged.post("/login", data={"password": "nouveau-mdp"})
    assert "Tableau de bord" in logged.get("/").text


def test_env_default_password_refused(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "changez-moi")
    c = TestClient(create_app(tmp_path / "d3", start_worker=False))
    assert c.get("/", follow_redirects=False).headers["location"] == "/setup"


def test_source_create_requests_scan(logged, app, tmp_path):
    app.state.orch._scan_requested = False
    logged.post("/sources/new?kind=nas", data={"name": "n", "enabled": "on", "mount_path": str(tmp_path),
                                               "policy": "all", "depth": "2"})
    assert app.state.orch._scan_requested


def test_actusnews_source_form_and_preview(logged, app):
    import httpx

    def api(req):
        if req.url.path == "/v1/history/years":
            return httpx.Response(200, json={"years": [{"year": 2026}]})
        return httpx.Response(200, json={"items": [{"id": 7, "title": "CP sept", "description_html": "<p>x</p>",
                                                    "issuer": {"label": "Acme"}}], "next_cursor": None})
    app.state.orch.http = httpx.Client(transport=httpx.MockTransport(api))
    r = logged.post("/sources/new?kind=actusnews", data={
        "name": "actusnews", "enabled": "on", "api_key": "act_secret", "lang": "fr",
        "files_mode": "always", "history_from_year": "2025", "f_company": "issuer.label"}, follow_redirects=False)
    assert r.status_code == 303
    src = db.list_sources(conn(app), "actusnews")[0]
    cfg = src["config"]
    assert app.state.box.decrypt(cfg["api_key_enc"]) == "act_secret"
    assert cfg["lang"] == "fr" and cfg["files_mode"] == "always" and cfg["history_from_year"] == 2025
    assert cfg["fields"]["company"] == "issuer.label"
    assert "act_secret" not in logged.get(f"/sources/{src['id']}").text
    page = logged.get(f"/sources/{src['id']}/preview").text
    assert "CP sept" in page and "Acme" in page
    assert "&#34;issuer&#34;" in page or "&quot;issuer&quot;" in page  # raw JSON sample shown
    assert db.list_sources(conn(app), "actusnews")[0]["config"]["api_key_enc"]


def test_benchmark_with_nothing_pending_is_explained(logged, app):
    orch = app.state.orch
    db.save_source(conn(app), "nas", "docs", True, {"mount_path": "/nonexistent"})
    logged.post("/mode", data={"mode": "benchmark"})
    orch.tick()
    assert load_settings(conn(app)).mode == "stop"
    page = logged.get("/partials/status").text
    assert "aucun document à traiter" in page.lower()


def test_requeue_all_done_documents(logged, app):
    from indexer.models import SourceItem
    c = conn(app)
    sid = db.save_source(c, "nas", "docs", True, {"mount_path": "/x"})
    ids = [db.upsert_document(c, SourceItem(source_id=sid, key=f"{i}.pdf", title="a", location="/x",
                                            doc_type="PDF", size=1, version="1"))[0] for i in range(3)]
    db.set_status(c, ids[0], "done", out_relpath="docs/0.pdf.docx")
    db.set_status(c, ids[1], "error", error="x")
    db.set_status(c, ids[2], "deleted")
    logged.post("/documents/requeue-all")
    assert [db.get_document(c, i)["status"] for i in ids] == ["pending", "pending", "deleted"]


def test_version_is_visible(logged, monkeypatch):
    import indexer
    monkeypatch.setattr(indexer, "__version__", "2026.12.14-abc1234")
    assert logged.get("/healthz").json()["version"] == "2026.12.14-abc1234"
    assert "2026.12.14-abc1234" in logged.get("/").text


def test_nas_source_extensions_from_form(logged, app, tmp_path):
    root = tmp_path / "d"; root.mkdir()
    (root / "a.pdf").write_bytes(b"x"); (root / "b.docx").write_bytes(b"x")
    logged.post("/sources/new?kind=nas", data={
        "name": "d", "enabled": "on", "mount_path": str(root), "policy": "all",
        "extensions": "pdf, .PDF"}, follow_redirects=False)
    src = db.list_sources(conn(app))[0]
    assert src["config"]["extensions"] == ["pdf"]
    page = logged.get(f"/sources/{src['id']}/preview").text
    assert "a.pdf" in page and "b.docx" not in page
    assert "pdf" in logged.get("/sources").text


def test_nas_preview_runs_in_background(logged, app, tmp_path, monkeypatch):
    import threading
    from indexer.web import app as webapp
    gate = threading.Event()
    real = webapp.scan_nas

    def slow(*a, **k):
        gate.wait(10)
        yield from real(*a, **k)
    monkeypatch.setattr(webapp, "scan_nas", slow)
    monkeypatch.setattr(webapp, "PREVIEW_SYNC_WAIT", 0.05)
    root = tmp_path / "d"; root.mkdir(); (root / "a.pdf").write_bytes(b"x")
    logged.post("/sources/new?kind=nas", data={"name": "d", "enabled": "on", "mount_path": str(root),
                                                "policy": "all"}, follow_redirects=False)
    sid = db.list_sources(conn(app))[0]["id"]
    page = logged.get(f"/sources/{sid}/preview").text
    assert "Parcours en cours" in page and "a.pdf" not in page
    gate.set()
    import time
    for _ in range(100):
        st = logged.get(f"/sources/{sid}/preview/status").text
        if "a.pdf" in st:
            break
        time.sleep(0.05)
    assert "a.pdf" in st
    # cached: no new walk
    monkeypatch.setattr(webapp, "scan_nas", lambda *a, **k: (_ for _ in ()).throw(AssertionError("rescan")))
    assert "a.pdf" in logged.get(f"/sources/{sid}/preview").text
    # explicit refresh rescans
    monkeypatch.setattr(webapp, "scan_nas", real)
    assert "a.pdf" in logged.get(f"/sources/{sid}/preview?refresh=1").text


def test_server_error_is_explained_and_logged(app, monkeypatch):
    c = TestClient(app, raise_server_exceptions=False)
    c.post("/setup", data={"password": "motdepasse1", "confirm": "motdepasse1"})
    c.post("/login", data={"password": "motdepasse1"})
    monkeypatch.setattr(db, "list_events", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom disque")))
    r = c.get("/events")
    assert r.status_code == 500 and "boom disque" in r.text
    monkeypatch.undo()
    assert any("boom disque" in e["message"] for e in db.list_events(conn(app), "error"))
