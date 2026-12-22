"""SharePoint destination through Microsoft Graph (app-only, client credentials)."""
from __future__ import annotations

import time
from pathlib import Path
from urllib.parse import quote, urlparse

import httpx

GRAPH = "https://graph.microsoft.com/v1.0"
SIMPLE_UPLOAD_MAX = 4 * 1024 * 1024
CHUNK = 5 * 1024 * 1024  # multiple of 320 KiB as required by Graph
TRANSIENT = {429, 500, 502, 503, 504}


class GraphError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status
        # throttling / temporary unavailability / network / site in maintenance (read-only):
        # worth retrying later, not a configuration problem
        low = msg.lower()
        self.transient = (status is None or status in TRANSIENT or status == 423
                          or "read only" in low or "read-only" in low or "readonly" in low)


def site_path(site_url: str) -> str:
    """Graph site address '<host>:/sites/<name>' from any URL of the site (pages, libraries…)."""
    url = site_url.strip()
    if "://" not in url:
        url = "https://" + url
    u = urlparse(url)
    parts = [p for p in u.path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() in ("sites", "teams"):
        return f"{u.hostname}:/{parts[0]}/{parts[1]}"
    return f"{u.hostname}:/"


class SharePointDestination:
    def __init__(self, tenant_id: str, client_id: str, client_secret: str, site_url: str,
                 library: str, folder: str, client: httpx.Client | None = None,
                 sleep=time.sleep, retries: int = 4):
        self.tenant_id, self.client_id, self.client_secret = tenant_id, client_id, client_secret
        self.site_url, self.library, self.folder = site_url, library, folder.strip("/")
        self.http = client or httpx.Client(timeout=120)
        self._sleep, self._retries = sleep, retries
        self._token: str | None = None
        self._token_exp = 0.0
        self._site: dict | None = None
        self._drive_id: str | None = None

    def _call(self, method: str, url: str, what: str, **kw) -> httpx.Response:
        """HTTP call retried on throttling (429) and temporary errors (5xx, network), honouring Retry-After."""
        for attempt in range(self._retries + 1):
            try:
                r = self.http.request(method, url, **kw)
            except httpx.TransportError as e:
                if attempt == self._retries:
                    raise GraphError(f"Échec {what} (réseau) : {e}") from e
                self._sleep(min(2 ** (attempt + 1), 60))
                continue
            if r.status_code not in TRANSIENT or attempt == self._retries:
                return r
            try:
                wait = float(r.headers.get("Retry-After", ""))
            except ValueError:
                wait = 2 ** (attempt + 1)
            self._sleep(min(max(wait, 1), 60))
        return r

    # ---- auth & discovery ----
    def _auth(self) -> dict:
        if not self._token or time.time() > self._token_exp - 60:
            r = self._call(
                "POST", f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token",
                "authentification Entra",
                data={"grant_type": "client_credentials", "client_id": self.client_id,
                      "client_secret": self.client_secret,
                      "scope": "https://graph.microsoft.com/.default"})
            self._check(r, "authentification Entra")
            body = r.json()
            self._token = body["access_token"]
            self._token_exp = time.time() + int(body.get("expires_in", 3600))
        return {"Authorization": f"Bearer {self._token}"}

    @staticmethod
    def _check(r: httpx.Response, what: str) -> None:
        if r.status_code >= 400:
            try:
                err = r.json().get("error")
                msg = err.get("message") if isinstance(err, dict) else (r.json().get("error_description") or err)
            except Exception:  # noqa: BLE001
                msg = r.text[:300]
            raise GraphError(f"Échec {what} (HTTP {r.status_code}) : {msg}", r.status_code)

    def _site_info(self) -> dict:
        if self._site is None:
            r = self._call("GET", f"{GRAPH}/sites/{site_path(self.site_url)}", "accès au site SharePoint",
                           headers=self._auth())
            self._check(r, "accès au site SharePoint")
            self._site = r.json()
        return self._site

    def _drive(self) -> str:
        if self._drive_id is None:
            site = self._site_info()
            r = self._call("GET", f"{GRAPH}/sites/{site['id']}/drives", "liste des bibliothèques", headers=self._auth())
            self._check(r, "liste des bibliothèques")
            for d in r.json().get("value", []):
                if d.get("name") == self.library:
                    self._drive_id = d["id"]
                    break
            else:
                names = ", ".join(d.get("name", "?") for d in r.json().get("value", []))
                raise RuntimeError(f"Bibliothèque « {self.library} » introuvable (disponibles : {names})")
        return self._drive_id

    def _item_url(self, relpath: str) -> str:
        full = "/".join(p for p in [self.folder, relpath.strip("/")] if p)
        return f"{GRAPH}/drives/{self._drive()}/root:/{quote(full, safe='/')}:"

    # ---- Destination protocol ----
    def put(self, relpath: str, file: Path) -> str:
        size = Path(file).stat().st_size
        base = self._item_url(relpath)
        if size <= SIMPLE_UPLOAD_MAX:
            r = self._call("PUT", f"{base}/content", f"envoi de {relpath}", content=Path(file).read_bytes(),
                           headers=self._auth())
            self._check(r, f"envoi de {relpath}")
            return r.json().get("id", "")
        r = self._call("POST", f"{base}/createUploadSession", f"session d'envoi de {relpath}", headers=self._auth(),
                           json={"item": {"@microsoft.graph.conflictBehavior": "replace"}})
        self._check(r, f"session d'envoi de {relpath}")
        upload_url = r.json()["uploadUrl"]
        with open(file, "rb") as f:
            start = 0
            while start < size:
                data = f.read(CHUNK)
                end = start + len(data) - 1
                rr = self._call("PUT", upload_url, f"envoi de {relpath}", content=data,
                                   headers={"Content-Range": f"bytes {start}-{end}/{size}",
                                            "Content-Length": str(len(data))})
                self._check(rr, f"envoi de {relpath}")
                start = end + 1
        return rr.json().get("id", "")

    def delete(self, relpath: str) -> None:
        r = self._call("DELETE", self._item_url(relpath).rstrip(":"), f"suppression de {relpath}",
                       headers=self._auth())
        if r.status_code == 404:
            return
        self._check(r, f"suppression de {relpath}")

    def test(self) -> str:
        site = self._site_info()
        self._drive()
        return f"Connexion OK : site « {site.get('displayName', site.get('name', '?'))} », bibliothèque « {self.library} »"
