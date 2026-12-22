import httpx
import pytest

from indexer.dest.local import LocalDestination
from indexer.dest.sharepoint import SharePointDestination


def test_local_roundtrip(tmp_path):
    dest = LocalDestination(tmp_path / "out")
    f = tmp_path / "a.docx"
    f.write_bytes(b"data")
    rid = dest.put("clients/Client A/a.pdf.docx", f)
    assert (tmp_path / "out/clients/Client A/a.pdf.docx").read_bytes() == b"data"
    assert rid.endswith("a.pdf.docx")
    dest.delete("clients/Client A/a.pdf.docx")
    dest.delete("clients/Client A/a.pdf.docx")  # idempotent
    assert not (tmp_path / "out/clients/Client A/a.pdf.docx").exists()


def test_local_rejects_escape(tmp_path):
    dest = LocalDestination(tmp_path / "out")
    f = tmp_path / "a.docx"
    f.write_bytes(b"x")
    with pytest.raises(ValueError):
        dest.put("../evil.docx", f)


class FakeGraph:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.delete_status = 204

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        if "login.microsoftonline.com" in url:
            return httpx.Response(200, json={"access_token": "tok", "expires_in": 3600})
        if url.endswith("/sites/contoso.sharepoint.com:/sites/Copilot"):
            return httpx.Response(200, json={"id": "SITE", "displayName": "Copilot"})
        if url.endswith("/sites/SITE/drives"):
            return httpx.Response(200, json={"value": [{"id": "DRV", "name": "Documents"}]})
        if request.method == "PUT" and url.endswith(":/content"):
            return httpx.Response(201, json={"id": "ITEM1"})
        if url.endswith(":/createUploadSession"):
            return httpx.Response(200, json={"uploadUrl": "https://upload.example/sess"})
        if url.startswith("https://upload.example/sess"):
            end, total = request.headers["Content-Range"].split(" ")[1].split("/")
            if int(end.split("-")[1]) + 1 == int(total):
                return httpx.Response(201, json={"id": "BIG"})
            return httpx.Response(202, json={})
        if request.method == "DELETE":
            return httpx.Response(self.delete_status)
        return httpx.Response(404, json={"error": {"message": f"unexpected {url}"}})


@pytest.fixture
def graph():
    return FakeGraph()


@pytest.fixture
def sp(graph):
    return SharePointDestination("TEN", "CID", "SECRET", "https://contoso.sharepoint.com/sites/Copilot",
                                 "Documents", "Copilot", client=httpx.Client(transport=httpx.MockTransport(graph)))


def test_small_put(sp, graph, tmp_path):
    f = tmp_path / "a.docx"
    f.write_bytes(b"small")
    assert sp.put("clients/Client A/é.docx", f) == "ITEM1"
    put = [r for r in graph.requests if r.method == "PUT"][0]
    assert put.url.raw_path.decode().endswith("/drives/DRV/root:/Copilot/clients/Client%20A/%C3%A9.docx:/content")
    assert put.headers["Authorization"] == "Bearer tok"
    token_calls = [r for r in graph.requests if "login.microsoftonline" in str(r.url)]
    sp.put("x.docx", f)
    assert len([r for r in graph.requests if "login.microsoftonline" in str(r.url)]) == len(token_calls) == 1


def test_big_put_uses_upload_session(sp, graph, tmp_path):
    f = tmp_path / "big.docx"
    f.write_bytes(b"z" * (11 * 1024 * 1024))
    assert sp.put("big.docx", f) == "BIG"
    chunks = [r for r in graph.requests if str(r.url).startswith("https://upload.example")]
    assert len(chunks) == 3
    assert chunks[0].headers["Content-Range"] == f"bytes 0-{5 * 1024 * 1024 - 1}/{11 * 1024 * 1024}"
    assert "Authorization" not in chunks[0].headers


def test_delete_404_ok(sp, graph):
    graph.delete_status = 404
    sp.delete("gone.docx")


def test_test_connection(sp):
    assert sp.test() == "Connexion OK : site « Copilot », bibliothèque « Documents »"


def test_missing_library(graph):
    sp = SharePointDestination("TEN", "CID", "S", "https://contoso.sharepoint.com/sites/Copilot",
                               "Nope", "", client=httpx.Client(transport=httpx.MockTransport(graph)))
    with pytest.raises(RuntimeError, match="Nope"):
        sp.test()


def test_site_path_is_normalized():
    from indexer.dest.sharepoint import site_path
    assert site_path("https://t.sharepoint.com/sites/ACTUSCopilot") == "t.sharepoint.com:/sites/ACTUSCopilot"
    assert site_path(" https://t.sharepoint.com/sites/X/SitePages/Accueil.aspx ") == "t.sharepoint.com:/sites/X"
    assert site_path("https://t.sharepoint.com/teams/Y/Shared%20Documents/Forms/AllItems.aspx") == "t.sharepoint.com:/teams/Y"
    assert site_path("t.sharepoint.com/sites/Z/") == "t.sharepoint.com:/sites/Z"
    assert site_path("https://t.sharepoint.com/") == "t.sharepoint.com:/"


def test_sharepoint_retries_transient_errors(graph, tmp_path):
    f = tmp_path / "a.docx"; f.write_bytes(b"x")
    real = graph.__call__
    fails = {"n": 2}

    def flaky(req):
        if req.method == "PUT" and fails["n"]:
            fails["n"] -= 1
            return httpx.Response(503, headers={"Retry-After": "1"})
        return real(req)
    slept = []
    sp = SharePointDestination("TEN", "CID", "S", "https://contoso.sharepoint.com/sites/Copilot", "Documents",
                               "Copilot", client=httpx.Client(transport=httpx.MockTransport(flaky)),
                               sleep=slept.append)
    assert sp.put("a.docx", f) == "ITEM1"
    assert slept == [1, 1]


def test_sharepoint_persistent_503_is_transient_error(graph, tmp_path):
    f = tmp_path / "a.docx"; f.write_bytes(b"x")

    def down(req):
        return httpx.Response(503) if req.method == "PUT" else graph(req)
    sp = SharePointDestination("TEN", "CID", "S", "https://contoso.sharepoint.com/sites/Copilot", "Documents",
                               "Copilot", client=httpx.Client(transport=httpx.MockTransport(down)),
                               sleep=lambda s: None)
    with pytest.raises(RuntimeError) as ei:
        sp.put("a.docx", f)
    assert ei.value.transient and "503" in str(ei.value)


def test_sharepoint_read_only_is_transient(graph, tmp_path):
    f = tmp_path / "a.docx"; f.write_bytes(b"x")

    def ro(req):
        if req.method == "PUT":
            return httpx.Response(403, json={"error": {"code": "accessDenied", "message": "Database Is Read Only"}})
        return graph(req)
    sp = SharePointDestination("TEN", "CID", "S", "https://contoso.sharepoint.com/sites/Copilot", "Documents",
                               "Copilot", client=httpx.Client(transport=httpx.MockTransport(ro)), sleep=lambda s: None)
    with pytest.raises(RuntimeError) as ei:
        sp.put("a.docx", f)
    assert ei.value.transient
