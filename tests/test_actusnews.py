import json

import httpx
import pytest

from indexer.secrets import SecretBox
from indexer.sources.actusnews import ActusnewsClient, ActusnewsConfig, parse_years, pick

TEXT = "<p>Le groupe annonce une hausse de 12 % de son chiffre d'affaires semestriel, portée par l'export.</p>"


def pub(i, files=None, **kw):
    return {"id": i, "title": f"CP {i}", "published_at": "2026-11-02T08:00:00+01:00",
            "company": {"name": "Acme"}, "url": f"https://www.actusnews.com/fr/{i}",
            "description_html": TEXT, "files": files or [], **kw}


class FakeApi:
    def __init__(self):
        self.calls: list[httpx.Request] = []
        self.acked: list[dict] = []
        self.sync_pages = {None: {"items": [pub(10), pub(11)], "next_cursor": "c2", "ack": "a1"},
                           "c2": {"items": [pub(12, files=[{"format": "PDF", "name": "cp12.pdf",
                                                            "url": "https://api.actusnews.com/files/12.pdf"}])],
                                  "next_cursor": None, "ack": "a2"}}
        self.fail_once: dict[str, int] = {}

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.calls.append(req)
        assert req.headers["Authorization"] == "Bearer KEY"
        path, q = req.url.path, dict(req.url.params)
        if path in self.fail_once and self.fail_once[path]:
            code = self.fail_once.pop(path)
            return httpx.Response(code, headers={"Retry-After": "0"}, json={"error": "x"})
        if path == "/v1/history/years":
            return httpx.Response(200, json={"years": [{"year": 2025, "publications": 2}, {"year": 2026, "publications": 1}]})
        if path == "/v1/history/publications":
            data = {"2025": {None: {"items": [pub(1), pub(2)], "next_cursor": None}},
                    "2026": {None: {"items": [pub(3)], "next_cursor": None}}}[q["year"]]
            return httpx.Response(200, json=data[q.get("cursor")])
        if path == "/v1/publications":
            return httpx.Response(200, json=self.sync_pages[q.get("cursor")])
        if path == "/v1/sync/ack":
            self.acked.append({"body": json.loads(req.content), "params": q})
            return httpx.Response(204)
        return httpx.Response(404)


@pytest.fixture
def box(tmp_path):
    return SecretBox(tmp_path / "k")


def client(box, api, **cfg):
    conf = ActusnewsConfig(api_key_enc=box.encrypt("KEY"), **cfg)
    return ActusnewsClient(conf, box, httpx.Client(transport=httpx.MockTransport(api)), sleep=lambda s: None)


def test_pick_and_years():
    assert pick({"a": {"b": "x"}}, "title, a.b") == "x"
    assert pick({"title": ""}, "title,headline") is None
    assert parse_years({"years": [{"year": 2025}, {"year": 2024}]}) == [2024, 2025]
    assert parse_years([2023, {"year": "2024"}]) == [2023, 2024]
    assert parse_years({"2022": {"publications": 3}, "2021": 1}) == [2021, 2022]


def test_history_import(box):
    api = FakeApi()
    items = client(box, api).fetch_history(source_id=1, from_year=2026)
    assert [i.key for i in items] == ["3"]
    items = client(box, api).fetch_history(source_id=1)
    assert [i.key for i in items] == ["1", "2", "3"]
    it = items[0]
    assert it.title == "CP 1" and it.client == "Acme"
    assert it.location == "https://www.actusnews.com/fr/1"
    assert it.inline_html == TEXT and it.doc_type == "Communiqué"


def test_sync_follows_cursor_and_returns_last_ack(box):
    api = FakeApi()
    items, ack = client(box, api, lang="fr").fetch_new(source_id=1)
    assert [i.key for i in items] == ["10", "11", "12"]
    assert ack == "a2"
    assert all(dict(c.url.params).get("lang") == "fr" for c in api.calls)
    assert dict(api.calls[1].url.params)["cursor"] == "c2"
    assert dict(api.calls[0].url.params)["limit"] == "200"


def test_pdf_files_become_documents_when_enabled(box):
    api = FakeApi()
    items, _ = client(box, api, index_files=True).fetch_new(source_id=1)
    pdf = [i for i in items if i.doc_type == "PDF"]
    assert len(pdf) == 1
    assert pdf[0].key == "12/cp12.pdf" and pdf[0].url == "https://api.actusnews.com/files/12.pdf"
    assert pdf[0].inline_html is None
    items, _ = client(box, api, index_files=False).fetch_new(source_id=1)
    assert not [i for i in items if i.doc_type == "PDF"]


def test_ack_posts_token_with_lang(box):
    api = FakeApi()
    client(box, api, lang="en").ack("a2")
    assert api.acked == [{"body": {"ack": "a2"}, "params": {"lang": "en"}}]


def test_409_restarts_without_cursor(box):
    api = FakeApi()
    api.fail_once["/v1/publications"] = 409
    items, ack = client(box, api).fetch_new(source_id=1)
    assert [i.key for i in items] == ["10", "11", "12"] and ack == "a2"


def test_429_waits_and_retries(box):
    api = FakeApi()
    api.fail_once["/v1/history/years"] = 429
    assert client(box, api).years() == [2025, 2026]


def test_401_is_explained(box):
    def handler(req):
        return httpx.Response(401, json={"error": "invalid"})
    c = ActusnewsClient(ActusnewsConfig(api_key_enc=box.encrypt("K")), box,
                        httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="Clé absente, invalide ou révoquée"):
        c.years()


def test_cloudflare_block_is_explained(box):
    def handler(req):
        return httpx.Response(403, text="<html>Sorry, you have been blocked</html>")
    c = ActusnewsClient(ActusnewsConfig(api_key_enc=box.encrypt("K")), box,
                        httpx.Client(transport=httpx.MockTransport(handler)), sleep=lambda s: None)
    with pytest.raises(RuntimeError, match="adresse IP"):
        c.years()


# ------------------------------------------------------------ orchestrator integration
from indexer import db  # noqa: E402
from indexer.dest.local import LocalDestination  # noqa: E402
from indexer.models import ExtractResult  # noqa: E402
from indexer.orchestrator import Orchestrator  # noqa: E402
from indexer.settings import Settings, save_settings  # noqa: E402


class FileApi(FakeApi):
    def __call__(self, req):
        if req.url.path.startswith("/files/"):
            self.calls.append(req)
            return httpx.Response(200, content=b"%PDF-1.4 fake")
        return super().__call__(req)


def seen_files(path, settings, workdir, free_ram_gb=None):
    return ExtractResult(markdown=f"# {path.name}\n\n" + "Texte du communiqué suffisamment long. " * 3,
                         engine="markitdown")


@pytest.fixture
def orch_env(tmp_path):
    api = FileApi()
    box = SecretBox(tmp_path / "data" / "secret.key")
    orch = Orchestrator(tmp_path / "data", box, destination_factory=lambda s: LocalDestination(tmp_path / "out"),
                        extractor=seen_files, http=httpx.Client(transport=httpx.MockTransport(api)))
    orch.sleep = lambda s: None
    save_settings(orch.conn, Settings(mode="continuous"))
    sid = db.save_source(orch.conn, "actusnews", "actusnews", True,
                         ActusnewsConfig(api_key_enc=box.encrypt("KEY"), index_files=True,
                                         history_from_year=2026).model_dump())
    return orch, api, sid, tmp_path / "out"


def run_idle(orch):
    n = 0
    while orch.tick() and n < 50:
        n += 1


def test_orchestrator_history_sync_and_ack_after_processing(orch_env):
    orch, api, sid, out = orch_env
    orch.scan()
    keys = {r["key"] for r in orch.conn.execute("SELECT key FROM documents")}
    assert keys == {"3", "10", "11", "12", "12/cp12.pdf"}
    assert api.acked == []  # nothing acked before processing
    run_idle(orch)
    statuses = {r["key"]: r["status"] for r in orch.conn.execute("SELECT key, status FROM documents")}
    assert set(statuses.values()) == {"done"}, statuses
    pdf_call = [c for c in api.calls if c.url.path.startswith("/files/")][0]
    assert pdf_call.headers["Authorization"] == "Bearer KEY"
    assert (out / "actusnews" / "12" / "cp12.pdf.docx").exists()
    orch.scan()  # everything processed → ack, history not re-imported
    assert api.acked[0]["body"] == {"ack": "a2"}
    assert sum(c.url.path == "/v1/history/years" for c in api.calls) == 1


def test_orchestrator_never_deletes_unseen_actusnews_items(orch_env):
    orch, api, sid, out = orch_env
    orch.scan()
    run_idle(orch)
    api.sync_pages = {None: {"items": [], "next_cursor": None, "ack": "a3"}}
    orch.scan()
    assert orch.conn.execute("SELECT COUNT(*) FROM documents WHERE status='done'").fetchone()[0] == 5


def test_orchestrator_api_error_is_logged(orch_env):
    orch, api, sid, out = orch_env
    api.fail_once["/v1/history/years"] = 401
    orch.scan()
    assert any("invalide" in e["message"] for e in db.list_events(orch.conn, "error"))


def test_version_changes_when_url_or_company_mapping_changes(box):
    api = FakeApi()
    a = client(box, api).items_from(1, [pub(5)])[0]
    b = client(box, api, fields={"url": "nope"}).items_from(1, [pub(5)])[0]
    c = client(box, api, fields={"company": "nope"}).items_from(1, [pub(5)])[0]
    assert len({a.version, b.version, c.version}) == 3


def test_editing_source_reimports_history_with_new_mapping(orch_env):
    orch, api, sid, out = orch_env
    orch.scan()
    run_idle(orch)
    assert db.get_document(orch.conn, orch.conn.execute(
        "SELECT id FROM documents WHERE key='3'").fetchone()[0])["client"] == "Acme"
    cfg = db.get_source(orch.conn, sid)["config"]
    cfg["fields"]["company"] = "title"
    db.save_source(orch.conn, "actusnews", "actusnews", True, cfg, source_id=sid)
    orch.source_changed(sid)
    orch.scan()
    doc = dict(orch.conn.execute("SELECT * FROM documents WHERE key='3'").fetchone())
    assert doc["client"] == "CP 3" and doc["status"] == "pending"
    assert sum(c.url.path == "/v1/history/years" for c in api.calls) == 2


def test_real_actusnews_schema():
    real = {"id": "communiques:95738", "type": "communiques", "company": "6267",
            "company_name": "EXAIL-TECHNOLOGIES", "title": "Nouvelle commande", "description_html": TEXT,
            "lov": [{"code": "001006", "labels": {"fr": {"type": "Informations privilégiées",
                                                          "subtype": "Autres communiqués"}}}],
            "language": "FR", "published_at": "2026-01-05T07:30:00+01:00",
            "files": [{"format": "pdf", "name": "cp.pdf", "size": 191326,
                       "url": "https://www.actusnews.com/documents_communiques/ACTUS-0-95738-cp.pdf"}]}
    box = SecretBox.__new__(SecretBox)
    c = ActusnewsClient(ActusnewsConfig(index_files=True), box, httpx.Client(), sleep=lambda s: None)
    cp, pdf = c.items_from(1, [real])
    assert cp.client == "EXAIL-TECHNOLOGIES" and cp.key == "communiques:95738"
    assert cp.location == "https://www.actusnews.com/documents_communiques/ACTUS-0-95738-cp.pdf"
    assert cp.doc_type == "Communiqué (Informations privilégiées — Autres communiqués)"
    assert pdf.doc_type == "PDF" and pdf.size == 191326
    assert c.auth_headers(pdf.url) == {}  # www.actusnews.com: no key sent


STUB = "<p>Télécharger le fichier correspondant.</p>"
LONG = "<p>" + "Le chiffre d'affaires du semestre progresse fortement. " * 8 + "</p>"
PDF = [{"format": "pdf", "name": "rapport.pdf", "size": 5000, "url": "https://www.actusnews.com/documents_communiques/r.pdf"}]


def _items(mode, body, files=PDF):
    c = ActusnewsClient(ActusnewsConfig(files_mode=mode), SecretBox.__new__(SecretBox), httpx.Client(), sleep=lambda s: None)
    return c.items_from(1, [{"id": "communiques:1", "title": "Rapport financier semestriel", "description_html": body,
                             "published_at": "2018-01-05T08:00:00+01:00", "files": files}])


def test_auto_uses_pdf_when_description_is_a_stub():
    (it,) = _items("auto", STUB)
    assert it.key == "communiques:1" and it.inline_html is None
    assert it.url == PDF[0]["url"] and it.size == 5000 and it.doc_type.startswith("Communiqué")
    assert it.title == "Rapport financier semestriel"


def test_auto_keeps_html_when_description_is_complete():
    (it,) = _items("auto", LONG)
    assert it.inline_html == LONG


def test_auto_without_pdf_keeps_stub_and_other_modes():
    (it,) = _items("auto", STUB, files=[])
    assert it.inline_html == STUB
    assert [i.doc_type for i in _items("always", LONG)] == ["Communiqué", "PDF"]
    (it,) = _items("never", STUB)
    assert it.inline_html == STUB


def test_legacy_index_files_means_always():
    c = ActusnewsClient(ActusnewsConfig(index_files=True), SecretBox.__new__(SecretBox), httpx.Client())
    assert c.files_mode == "always"


def test_history_refused_does_not_block_realtime_sync(orch_env):
    orch, api, sid, out = orch_env
    api.fail_once["/v1/history/years"] = 403
    orch.scan()
    keys = {r["key"] for r in orch.conn.execute("SELECT key FROM documents")}
    assert keys and "3" not in keys  # real-time publications imported, history skipped
    errs = [e["message"] for e in db.list_events(orch.conn, "error")]
    assert len(errs) == 1 and "historique" in errs[0].lower()
    orch.scan()  # not retried every hour
    assert sum(c.url.path == "/v1/history/years" for c in api.calls) == 1
    assert len(db.list_events(orch.conn, "error")) == 1
