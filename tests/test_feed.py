import httpx
import pytest

from indexer.secrets import SecretBox
from indexer.sources.feed import FeedConfig, fetch_entries, get_path

RSS = """<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>
<item><title>Résultats S1</title><link>https://actusnews.com/fr/x/1</link><guid>g1</guid>
<pubDate>Mon, 02 Nov 2026 08:00:00 GMT</pubDate><description>&lt;p&gt;Hausse du CA&lt;/p&gt;</description></item>
<item><title>Vieux</title><link>https://actusnews.com/fr/x/0</link><guid>g0</guid>
<pubDate>Mon, 02 Nov 2020 08:00:00 GMT</pubDate><description>old</description></item>
</channel></rss>"""


@pytest.fixture
def box(tmp_path):
    return SecretBox(tmp_path / "k")


def client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_get_path():
    assert get_path({"a": {"b": [{"c": 3}]}}, "a.b.0.c") == 3
    assert get_path([1], "") == [1]
    assert get_path({"a": 1}, "x.y") is None


def test_json_nested_with_header_auth(box):
    seen = {}

    def handler(req):
        seen["key"] = req.headers.get("X-API-KEY")
        return httpx.Response(200, json={"data": {"items": [
            {"id": 7, "title": "CP", "date": "2026-11-02T08:00:00", "content": "<p>Texte</p>",
             "url": "https://actusnews.com/7", "company": "Acme"}]}})

    cfg = FeedConfig(url="https://api.actusnews.com/feed", items_path="data.items",
                     api_key_enc=box.encrypt("SECRET"))
    items = fetch_entries(3, cfg, box, client(handler))
    assert seen["key"] == "SECRET"
    assert len(items) == 1
    it = items[0]
    assert (it.source_id, it.key, it.title, it.client) == (3, "7", "CP", "Acme")
    assert it.location == "https://actusnews.com/7"
    assert it.inline_html == "<p>Texte</p>"
    assert it.doc_type == "Communiqué"
    assert it.version == "2026-11-02T08:00:00"


def test_query_auth_and_pagination(box):
    calls = []

    def handler(req):
        calls.append(dict(req.url.params))
        page = int(req.url.params["page"])
        items = [{"id": page, "title": f"p{page}", "content": "x"}] if page <= 2 else []
        return httpx.Response(200, json=items)

    cfg = FeedConfig(url="https://api/x", auth_mode="query", auth_name="key", api_key_enc=box.encrypt("K"),
                     page_param="page", limit_param="limit", limit=1)
    items = fetch_entries(1, cfg, box, client(handler))
    assert [i.key for i in items] == ["1", "2"]
    assert calls[0] == {"key": "K", "page": "1", "limit": "1"}
    assert len(calls) == 3


def test_rss_with_since_filter(box):
    cfg = FeedConfig(url="https://api/rss", format="rss", auth_mode="none", since="2025-01-01")
    items = fetch_entries(1, cfg, box, client(lambda r: httpx.Response(200, text=RSS)))
    assert len(items) == 1
    it = items[0]
    assert it.key == "g1" and it.title == "Résultats S1"
    assert it.location == "https://actusnews.com/fr/x/1"
    assert "Hausse du CA" in it.inline_html


def test_http_error_is_explicit(box):
    cfg = FeedConfig(url="https://api/x", auth_mode="none")
    with pytest.raises(RuntimeError, match="402"):
        fetch_entries(1, cfg, box, client(lambda r: httpx.Response(402, text="Payment Required")))
