"""Generic web feed source (JSON or RSS), configured from the UI — used for the Actusnews API."""
from __future__ import annotations

import hashlib
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import Any, Literal

import feedparser
import httpx
from pydantic import BaseModel, Field

from ..models import SourceItem
from ..secrets import SecretBox

DEFAULT_MAP = {"id": "id", "title": "title", "date": "date", "body": "content", "url": "url", "company": "company"}


class FeedConfig(BaseModel):
    url: str
    format: Literal["json", "rss"] = "json"
    auth_mode: Literal["none", "header", "query"] = "header"
    auth_name: str = "X-API-KEY"
    api_key_enc: str = ""
    items_path: str = ""
    field_map: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_MAP))
    page_param: str = ""
    limit_param: str = ""
    limit: int = Field(100, ge=1)
    max_pages: int = Field(50, ge=1)
    since: str = ""  # ISO date; entries older are ignored
    extra_params: dict[str, str] = Field(default_factory=dict)


def get_path(obj: Any, dotted: str) -> Any:
    if not dotted:
        return obj
    for part in dotted.split("."):
        if isinstance(obj, list) and part.isdigit():
            idx = int(part)
            obj = obj[idx] if idx < len(obj) else None
        elif isinstance(obj, dict):
            obj = obj.get(part)
        else:
            return None
        if obj is None:
            return None
    return obj


def _parse_date(v: Any) -> datetime | None:
    if not v:
        return None
    s = str(v).strip()
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        pass
    try:
        return parsedate_to_datetime(s)
    except (TypeError, ValueError):
        return None


def _naive(d: datetime) -> datetime:
    return d.replace(tzinfo=None) if d.tzinfo else d


def _request(cfg: FeedConfig, box: SecretBox, http: httpx.Client, page: int | None) -> httpx.Response:
    params: dict[str, str] = dict(cfg.extra_params)
    headers: dict[str, str] = {}
    key = box.decrypt(cfg.api_key_enc) if cfg.api_key_enc else ""
    if key and cfg.auth_mode == "header":
        headers[cfg.auth_name] = key
    elif key and cfg.auth_mode == "query":
        params[cfg.auth_name] = key
    if page is not None and cfg.page_param:
        params[cfg.page_param] = str(page)
        if cfg.limit_param:
            params[cfg.limit_param] = str(cfg.limit)
    r = http.get(cfg.url, params=params, headers=headers, timeout=60)
    if r.status_code >= 400:
        raise RuntimeError(f"Flux {cfg.url} : HTTP {r.status_code} — {r.text[:200]}"
                           + (" (adresse IP non autorisée ?)" if r.status_code in (401, 402, 403) else ""))
    return r


def _entries_json(cfg: FeedConfig, payload: Any) -> list[dict]:
    raw = get_path(payload, cfg.items_path)
    if not isinstance(raw, list):
        raise RuntimeError(f"Réponse inattendue : « {cfg.items_path or '(racine)'} » n'est pas une liste "
                           f"(extrait : {str(payload)[:150]})")
    fm = {**DEFAULT_MAP, **cfg.field_map}
    return [{k: get_path(e, fm[k]) for k in DEFAULT_MAP} for e in raw if isinstance(e, dict)]


def _entries_rss(text: str) -> list[dict]:
    feed = feedparser.parse(text)
    out = []
    for e in feed.entries:
        body = ""
        if e.get("content"):
            body = e["content"][0].get("value", "")
        body = body or e.get("summary", "") or e.get("description", "")
        out.append({"id": e.get("id") or e.get("link"), "title": e.get("title"),
                    "date": e.get("published") or e.get("updated"), "body": body,
                    "url": e.get("link"), "company": e.get("author")})
    return out


def fetch_entries(source_id: int, cfg: FeedConfig, box: SecretBox, http: httpx.Client) -> list[SourceItem]:
    pages = range(1, cfg.max_pages + 1) if cfg.page_param else [None]
    raw: list[dict] = []
    for page in pages:
        r = _request(cfg, box, http, page)
        batch = _entries_rss(r.text) if cfg.format == "rss" else _entries_json(cfg, r.json())
        if not batch:
            break
        raw.extend(batch)
    since = _parse_date(cfg.since) if cfg.since else None

    items: list[SourceItem] = []
    seen: set[str] = set()
    for e in raw:
        body = str(e.get("body") or "")
        ident = e.get("id") or e.get("url") or hashlib.sha1(body.encode()).hexdigest()[:16]
        key = str(ident)
        if key in seen:
            continue
        seen.add(key)
        date = _parse_date(e.get("date"))
        if since and date and _naive(date) < _naive(since):
            continue
        url = str(e.get("url") or "")
        items.append(SourceItem(
            source_id=source_id, key=key, title=str(e.get("title") or key),
            location=url or cfg.url, doc_type="Communiqué", size=len(body.encode()),
            version=str(e.get("date") or hashlib.sha1(body.encode()).hexdigest()[:12]),
            inline_html=body, url=url or None,
            client=str(e["company"]) if e.get("company") else None,
            modified=_naive(date) if date else None,
        ))
    return items
