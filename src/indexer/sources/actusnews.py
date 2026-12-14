"""Actusnews API connector (https://api.actusnews.com/).

- Incremental sync: GET /v1/publications (cursor pagination) then POST /v1/sync/ack once
  everything has been processed. Without ack the server keeps replaying from the last
  acknowledged position, so a re-fetch is harmless (documents are upserted by id).
- History backfill: GET /v1/history/years + /v1/history/publications?year=… (does not move
  the sync position).
- Optional: attached PDF files (files[]) become separate documents.

The publication schema (title/date/company field names) is not documented: field names are
configurable as comma-separated candidates, the first non-empty value wins.
"""
from __future__ import annotations

import hashlib
import html
import re
import time

from typing import Literal, Any, Callable
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from ..models import SourceItem
from ..secrets import SecretBox
from .feed import _naive, _parse_date, get_path

API_HOST = "api.actusnews.com"
DEFAULT_FIELDS = {
    "id": "id,uuid,publication_id",
    "title": "title,headline,subject,name",
    "date": "published_at,publication_date,date,datetime,published,created_at",
    "company": "company_name,company.name,issuer.name,company,issuer,societe,emetteur",
    "url": "url,link,permalink,web_url,files.0.url",
    "category": "lov.0.labels.fr,category,rubrique",
    "body": "description_html,description,content_html,content,body",
}


class ActusnewsConfig(BaseModel):
    base_url: str = "https://api.actusnews.com"
    api_key_enc: str = ""
    lang: str = ""  # "", "fr" or "en" — separate sync positions per language
    index_files: bool = False  # legacy: True = files_mode "always"
    # auto: description HTML, replaced by the attached PDF when it is only a stub
    # ("Télécharger le fichier correspondant.") ; never: HTML only ; always: HTML + every PDF
    files_mode: Literal["auto", "never", "always"] = "auto"
    min_body_chars: int = Field(300, ge=0)
    history_from_year: int = 0  # 0 = no history import
    fields: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_FIELDS))
    max_pages: int = Field(500, ge=1)


def pick(obj: Any, candidates: str) -> Any:
    for path in (c.strip() for c in candidates.split(",")):
        if not path:
            continue
        v = get_path(obj, path)
        if v not in (None, "", [], {}):
            return v
    return None


def parse_years(payload: Any) -> list[int]:
    """Accepts {"years": [...]}, a bare list, or a {year: count} mapping."""
    raw = payload.get("years", payload.get("items", payload)) if isinstance(payload, dict) else payload
    years: set[int] = set()
    if isinstance(raw, dict):
        raw = list(raw.keys())
    for e in raw or []:
        v = e.get("year") if isinstance(e, dict) else e
        try:
            years.add(int(v))
        except (TypeError, ValueError):
            continue
    return sorted(years)


def _explain(status: int, text: str) -> str:
    low = text.lower()
    if status == 403 and ("cloudflare" in low or "you have been blocked" in low or "attention required" in low):
        return ("bloqué par le pare-feu Actusnews (Cloudflare) — l'adresse IP publique du NAS doit être "
                "autorisée par Actusnews")
    return {
        400: "requête invalide (paramètre ou curseur incorrect)",
        401: "Clé absente, invalide ou révoquée",
        402: "accès refusé (adresse IP non autorisée ?)",
        403: "accès refusé : compte en pause, hors contrat, historique non autorisé ou adresse IP non autorisée",
        404: "ressource introuvable",
        409: "position de synchronisation obsolète",
    }.get(status, "erreur du serveur Actusnews")


class ActusnewsError(RuntimeError):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


class ActusnewsClient:
    def __init__(self, cfg: ActusnewsConfig, box: SecretBox, http: httpx.Client,
                 sleep: Callable[[float], None] = time.sleep, retries: int = 4):
        self.cfg = cfg
        self.box = box
        self.http = http
        self.sleep = sleep
        self.retries = retries
        self.files_mode = "always" if cfg.index_files else cfg.files_mode
        self.fields = {**DEFAULT_FIELDS, **{k: v for k, v in cfg.fields.items() if v.strip()}}

    # ------------------------------------------------------------- http
    def auth_headers(self, url: str | None = None) -> dict[str, str]:
        """Bearer header — only sent to Actusnews hosts."""
        if url is not None and urlparse(url).hostname not in (API_HOST, urlparse(self.cfg.base_url).hostname):
            return {}
        key = self.box.decrypt(self.cfg.api_key_enc) if self.cfg.api_key_enc else ""
        return {"Authorization": f"Bearer {key}"} if key else {}

    def _params(self, extra: dict | None = None) -> dict[str, str]:
        p = {"lang": self.cfg.lang} if self.cfg.lang else {}
        return {**p, **{k: str(v) for k, v in (extra or {}).items() if v is not None}}

    def request(self, method: str, path: str, params: dict | None = None, json: Any = None) -> httpx.Response:
        url = self.cfg.base_url.rstrip("/") + path
        for attempt in range(self.retries + 1):
            r = self.http.request(method, url, params=self._params(params), json=json,
                                  headers={**self.auth_headers(), "Accept": "application/json"}, timeout=60)
            if r.status_code == 429 and attempt < self.retries:
                try:
                    wait = float(r.headers.get("Retry-After", "5"))
                except ValueError:
                    wait = 5.0
                self.sleep(min(max(wait, 0), 120))
                continue
            if r.status_code >= 500 and attempt < self.retries:
                self.sleep(2 ** attempt)
                continue
            if r.status_code >= 400:
                raise ActusnewsError(r.status_code, f"Actusnews {path} : HTTP {r.status_code} — "
                                                    f"{_explain(r.status_code, r.text)}")
            return r
        raise AssertionError("unreachable")

    # ---------------------------------------------------------- mapping
    def items_from(self, source_id: int, pubs: list[dict]) -> list[SourceItem]:
        f = self.fields
        out: list[SourceItem] = []
        for p in pubs:
            if not isinstance(p, dict):
                continue
            body = str(pick(p, f["body"]) or "")
            title = str(pick(p, f["title"]) or "")
            date_raw = pick(p, f["date"])
            ident = pick(p, f["id"]) or hashlib.sha1((title + body).encode()).hexdigest()[:16]
            key = str(ident)
            url = pick(p, f["url"])
            url = str(url) if url else None
            company = pick(p, f["company"])
            category = pick(p, f.get("category", ""))
            if isinstance(category, dict):
                category = " — ".join(str(v) for v in category.values() if isinstance(v, (str, int)) and str(v))
            doc_type = f"Communiqué ({category})" if category else "Communiqué"
            date = _parse_date(date_raw)
            version = hashlib.sha1(f"{title}\n{date_raw}\n{url}\n{company}\n{body}".encode()).hexdigest()[:16]
            location = url or f"Actusnews — publication {key}"
            client = str(company) if company else None
            modified = _naive(date) if date else None
            pdfs = []
            for fl in p.get("files") or []:
                if not isinstance(fl, dict) or not fl.get("url"):
                    continue
                name = str(fl.get("name") or fl["url"].rsplit("/", 1)[-1])
                if str(fl.get("format", "")).upper() == "PDF" or name.lower().endswith(".pdf"):
                    pdfs.append((name, fl))
            text_len = len(re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", body))).strip())
            if self.files_mode == "auto" and pdfs and text_len < self.cfg.min_body_chars:
                name, fl = pdfs[0]
                out.append(SourceItem(
                    source_id=source_id, key=key, title=title or f"Communiqué {key}", location=url or str(fl["url"]),
                    doc_type=doc_type, size=int(fl.get("size") or 0),
                    version=hashlib.sha1(f"{version}/pdf/{name}".encode()).hexdigest()[:16],
                    url=str(fl["url"]), client=client, modified=modified))
                continue
            out.append(SourceItem(
                source_id=source_id, key=key, title=title or f"Communiqué {key}", location=location,
                doc_type=doc_type, size=len(body.encode()), version=version, inline_html=body,
                url=url, client=client, modified=modified))
            if self.files_mode != "always":
                continue
            for name, fl in pdfs:
                out.append(SourceItem(
                    source_id=source_id, key=f"{key}/{name}", title=f"{title or key} — {name}",
                    location=location, doc_type="PDF", size=int(fl.get("size") or 0),
                    version=hashlib.sha1(f"{version}/{name}".encode()).hexdigest()[:16],
                    url=str(fl["url"]), client=client, modified=modified))
        return out

    # -------------------------------------------------------------- api
    def _pages(self, path: str, params: dict) -> tuple[list[dict], Any]:
        pubs: list[dict] = []
        cursor, ack = None, None
        for _ in range(self.cfg.max_pages):
            data = self.request("GET", path, {**params, "limit": 200, "cursor": cursor}).json()
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise RuntimeError(f"Actusnews {path} : réponse inattendue ({str(data)[:150]})")
            pubs.extend(data["items"])
            ack = data.get("ack", ack)
            cursor = data.get("next_cursor")
            if not cursor:
                break
        return pubs, ack

    def years(self) -> list[int]:
        return parse_years(self.request("GET", "/v1/history/years").json())

    def fetch_history(self, source_id: int, from_year: int | None = None) -> list[SourceItem]:
        start = from_year or self.cfg.history_from_year or 0
        pubs: list[dict] = []
        for y in self.years():
            if y >= start:
                pubs.extend(self._pages("/v1/history/publications", {"year": y})[0])
        return self.items_from(source_id, pubs)

    def fetch_new(self, source_id: int) -> tuple[list[SourceItem], Any]:
        """New publications since the last ack, plus the ack token to confirm once processed."""
        try:
            pubs, ack = self._pages("/v1/publications", {})
        except ActusnewsError as e:
            if e.status != 409:
                raise
            pubs, ack = self._pages("/v1/publications", {})  # restart without cursor
        return self.items_from(source_id, pubs), ack

    def ack(self, token: Any) -> None:
        self.request("POST", "/v1/sync/ack", json={"ack": token})

    def preview(self, source_id: int, n: int = 10) -> tuple[list[SourceItem], dict | None, list[int]]:
        """Latest publications from the history (the sync position is untouched)."""
        ys = self.years()
        for y in reversed(ys):
            data = self.request("GET", "/v1/history/publications", {"year": y, "limit": n}).json()
            items = data.get("items") if isinstance(data, dict) else None
            if items:
                return self.items_from(source_id, items[:n]), items[0], ys
        return [], None, ys
