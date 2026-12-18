"""Orchestration: operating modes, source sync (incl. deletions), document processing."""
from __future__ import annotations

import html
import json
import logging
import re
import resource
import sys
import threading
import time
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from . import db
from .clean import clean_markdown
from .dest import Destination, build_destination
from .extract.runner import extract as default_extract
from .models import Provenance, SourceItem
from .quota import QuotaExceeded, TempWorkspace
from .secrets import SecretBox
from .settings import Settings, get_kv, load_settings, save_settings, set_kv
from .sources.actusnews import ActusnewsClient, ActusnewsConfig
from .sources.feed import FeedConfig, fetch_entries
from .sources.nas import NasConfig, NasScanError, is_allowed, scan_nas

log = logging.getLogger("indexer")
GB = 1024 ** 3
MB = 1024 ** 2
_BAD_CHARS = re.compile(r'["*:<>?\\|#%\x00-\x1f]')
EMPTY_MSG = "Aucun texte extractible (probablement un scan ou un document image)."
DEST_FIELDS = {"destination", "sp_tenant_id", "sp_client_id", "sp_client_secret_enc", "sp_site_url",
               "sp_library", "sp_folder"}
DEST_KV = "published_destination"
# the secret is excluded: Fernet ciphertexts differ even for the same secret
DEST_FP_FIELDS = DEST_FIELDS - {"sp_client_secret_enc"}


DEST_RETRY_MINUTES = 15


class DestinationError(RuntimeError):
    """The destination refused a write: pause (or wait, if temporary) instead of failing every document."""

    def __init__(self, msg: str, transient: bool = False):
        super().__init__(msg)
        self.transient = transient


def in_night_window(now: datetime, start: str, end: str) -> bool:
    t = now.hour * 60 + now.minute
    s = int(start[:2]) * 60 + int(start[3:])
    e = int(end[:2]) * 60 + int(end[3:])
    if s == e:
        return True
    return s <= t < e if s < e else (t >= s or t < e)


def _safe_segment(seg: str) -> str:
    seg = _BAD_CHARS.sub("_", seg).strip(" .")
    return seg[:120] or "_"


def safe_relpath(source_name: str, key: str) -> str:
    """Destination path for a document: <source>/<key path>.docx with SharePoint-safe segments."""
    parts = [_safe_segment(source_name)] + [_safe_segment(p) for p in PurePosixPath(key).parts]
    return "/".join(parts) + ".docx"


def _max_child_rss_mb() -> int:
    rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return int(rss / MB) if sys.platform == "darwin" else int(rss / 1024)


class Orchestrator:
    def __init__(self, data_dir: Path, secret_box: SecretBox,
                 destination_factory: Callable[[Settings], Destination] | None = None,
                 extractor: Callable = default_extract, http: httpx.Client | None = None):
        self.data_dir = Path(data_dir)
        self.box = secret_box
        self.conn = db.connect(self.data_dir / "app.db")
        self.destination_factory = destination_factory or (
            lambda s: build_destination(s, self.box, self.data_dir))
        self.extractor = extractor
        self.http = http or httpx.Client(timeout=60, follow_redirects=True)
        self.lock = threading.RLock()
        self.state: dict = {"current": None, "last_scan": None, "batch": None, "last_batch": None,
                            "message": "", "last_error": None}
        self._scan_requested = False
        self._dest: Destination | None = None
        self._dest_key: str | None = None
        self.sleep = time.sleep

    # ------------------------------------------------------------------ helpers
    def request_scan(self) -> None:
        self._scan_requested = True

    def settings(self) -> Settings:
        return load_settings(self.conn)

    def destination(self, s: Settings) -> Destination:
        key = s.model_dump_json(include=DEST_FIELDS)
        if self._dest is None or key != self._dest_key:
            self._dest, self._dest_key = self.destination_factory(s), key
        return self._dest

    def workspace(self, s: Settings) -> TempWorkspace:
        ws = TempWorkspace(self.data_dir / "tmp", s.temp_quota_gb)
        ws.quota_bytes = s.temp_quota_gb * GB
        return ws

    def _event(self, level: str, msg: str, doc_id: int | None = None) -> None:
        getattr(log, "error" if level == "error" else "info")(msg)
        db.log_event(self.conn, level, msg, doc_id)

    def _unpublish(self, s: Settings, doc: dict, status: str = "deleted", error: str | None = None) -> None:
        if doc.get("out_relpath"):
            try:
                self.destination(s).delete(doc["out_relpath"])
            except Exception as e:  # noqa: BLE001
                msg = f"Suppression impossible de {doc['out_relpath']} : {e}"
                self._event("error", msg, doc["id"])
                db.set_status(self.conn, doc["id"], "error", error=msg)
                return
        db.set_status(self.conn, doc["id"], status, out_relpath=None, remote_id=None, error=error)

    # --------------------------------------------------------------------- scan
    def source_items(self, src: dict, s: Settings) -> list[SourceItem] | None:
        """Items for a source, or None when the source is unavailable (no deletion then)."""
        if src["kind"] == "nas":
            cfg = NasConfig(**src["config"])
            root = Path(cfg.mount_path)
            if not root.is_dir() or not any(root.iterdir()):
                self._event("error", f"Source « {src['name']} » : dossier {root} vide ou absent "
                                     "(volume non monté ?) — aucune suppression effectuée.")
                return None
            try:
                return list(scan_nas(src["id"], cfg, s))
            except NasScanError as e:
                self._event("error", f"Source « {src['name']} » : {e} — scan incomplet, aucune suppression effectuée.")
                return None
        cfg = FeedConfig(**src["config"])
        try:
            items = fetch_entries(src["id"], cfg, self.box, self.http)
        except Exception as e:  # noqa: BLE001
            self._event("error", f"Source « {src['name']} » : {e}")
            return None
        if not items and self.conn.execute(
                "SELECT 1 FROM documents WHERE source_id=? AND status='done' LIMIT 1", (src["id"],)).fetchone():
            self._event("error", f"Source « {src['name']} » : flux vide alors que des communiqués sont publiés — "
                                 "aucune suppression effectuée.")
            return None
        return items

    def source_changed(self, source_id: int) -> None:
        """A source was edited: re-read Actusnews history with the new settings at next scan."""
        set_kv(self.conn, f"actusnews_history:{source_id}", "")
        self.request_scan()

    def actusnews_client(self, src: dict) -> ActusnewsClient:
        return ActusnewsClient(ActusnewsConfig(**src["config"]), self.box, self.http, sleep=self.sleep)

    def sync_actusnews(self, src: dict) -> int | None:
        """Incremental Actusnews sync. Never deletes: the API only returns what is new.

        The ack is sent only once every document of the source has been processed (attached
        files must be downloaded before acking); until then the server replays the same items,
        which are upserted idempotently."""
        sid, cli = src["id"], self.actusnews_client(src)
        ack_kv, hist_kv = f"actusnews_ack:{sid}", f"actusnews_history:{sid}"
        changed = 0
        try:
            pending_ack = get_kv(self.conn, ack_kv)
            if pending_ack and not self.conn.execute(
                    "SELECT 1 FROM documents WHERE source_id=? AND status='pending' LIMIT 1", (sid,)).fetchone():
                try:
                    cli.ack(json.loads(pending_ack))
                except Exception as e:  # noqa: BLE001
                    if getattr(e, "status", None) != 409:
                        raise
                    self._event("info", f"Source « {src['name']} » : accusé de réception obsolète, ignoré.")
                set_kv(self.conn, ack_kv, "")
            year = cli.cfg.history_from_year
            if year and get_kv(self.conn, hist_kv) not in (str(year), f"refused:{year}"):
                try:
                    hist = cli.fetch_history(sid)
                except Exception as e:  # noqa: BLE001
                    if getattr(e, "status", None) not in (401, 403):
                        raise
                    # history not allowed for this key: say it once, keep the real-time sync running
                    set_kv(self.conn, hist_kv, f"refused:{year}")
                    self._event("error", f"Source « {src['name']} » : import de l'historique refusé ({e}). "
                                         "La synchronisation des nouveaux communiqués continue. Si ce compte n'a pas "
                                         "le droit « historique », videz le champ « Importer l'historique depuis "
                                         "l'année » de la source.")
                else:
                    for it in hist:
                        changed += db.upsert_document(self.conn, it)[1]
                    set_kv(self.conn, hist_kv, str(year))
                    self._event("info", f"Source « {src['name']} » : historique importé depuis {year} "
                                        f"({len(hist)} élément(s)).")
            items, ack = cli.fetch_new(sid)
            for it in items:
                changed += db.upsert_document(self.conn, it)[1]
            set_kv(self.conn, ack_kv, json.dumps(ack))
        except Exception as e:  # noqa: BLE001
            self._event("error", f"Source « {src['name']} » : {e}")
            return None
        return changed

    def scan(self) -> dict:
        s = self.settings()
        stats = {"new_or_changed": 0, "deleted": 0, "sources": 0}
        active_ids = set()
        for src in db.list_sources(self.conn):
            if not src["enabled"]:
                continue
            active_ids.add(src["id"])
            if src["kind"] == "actusnews":
                changed = self.sync_actusnews(src)
                if changed is not None:
                    stats["sources"] += 1
                    stats["new_or_changed"] += changed
                continue
            items = self.source_items(src, s)
            if items is None:
                continue
            stats["sources"] += 1
            seen = set()
            for it in items:
                seen.add(it.key)
                _, changed = db.upsert_document(self.conn, it)
                stats["new_or_changed"] += changed
            for doc in self.conn.execute(
                    "SELECT * FROM documents WHERE source_id=? AND status!='deleted'", (src["id"],)).fetchall():
                if doc["key"] not in seen:
                    self._unpublish(s, dict(doc))
                    stats["deleted"] += 1
        # documents of disabled or removed sources are unpublished
        for doc in self.conn.execute("SELECT * FROM documents WHERE status!='deleted'").fetchall():
            if doc["source_id"] not in active_ids:
                self._unpublish(s, dict(doc))
                stats["deleted"] += 1
        self.state["last_scan"] = time.time()
        self._scan_requested = False
        self._event("info", f"Scan terminé : {stats['sources']} source(s), {stats['new_or_changed']} "
                            f"nouveau(x)/modifié(s), {stats['deleted']} retiré(s).")
        return stats

    # ---------------------------------------------------------------- process
    def next_pending(self) -> dict | None:
        r = self.conn.execute(
            "SELECT * FROM documents WHERE status='pending' ORDER BY updated_at, id LIMIT 1").fetchone()
        return dict(r) if r else None

    def process_one(self, doc: dict) -> str:
        s = self.settings()
        src = db.get_source(self.conn, doc["source_id"])
        if src is None:
            db.set_status(self.conn, doc["id"], "deleted")
            return "deleted"
        if not src["enabled"] or (src["kind"] == "nas" and not is_allowed(
                PurePosixPath(doc["key"]), NasConfig(**src["config"]), s)):
            self._unpublish(s, doc)
            return "deleted"
        self.state["current"] = {"id": doc["id"], "title": doc["title"], "started": time.time()}
        t0 = time.time()
        ws = self.workspace(s)
        try:
            try:
                ws.check_fits(doc["size"] or 0)
            except QuotaExceeded as e:
                self._unpublish(s, doc, "skipped", str(e))
                self._event("info", f"Ignoré : {doc['title']} — {e}", doc["id"])
                return "skipped"
            with ws.job_dir() as job:
                if src["kind"] == "nas":
                    path = Path(src["config"]["mount_path"]) / doc["key"]
                    if not path.exists():
                        self._unpublish(s, doc)
                        return "deleted"
                    filename = path.name
                elif doc.get("payload") is None and doc.get("url"):
                    filename = PurePosixPath(doc["key"]).name or "document.pdf"
                    path = job / ("document" + (PurePosixPath(filename).suffix or ".pdf"))
                    headers = (self.actusnews_client(src).auth_headers(doc["url"])
                               if src["kind"] == "actusnews" else {})
                    try:
                        ws.download(self.http, doc["url"], path, headers=headers, timeout=300)
                        doc["size"] = path.stat().st_size
                        self.conn.execute("UPDATE documents SET size=? WHERE id=?", (doc["size"], doc["id"]))
                    except QuotaExceeded as e:
                        self._unpublish(s, doc, "skipped", str(e))
                        self._event("info", f"Ignoré : {doc['title']} — {e}", doc["id"])
                        return "skipped"
                else:
                    path = job / "communique.html"
                    path.write_text(f"<html><body><h1>{html.escape(doc['title'] or '')}</h1>{doc.get('payload') or ''}</body></html>",
                                    encoding="utf-8")
                    filename = doc["title"]
                res = self.extractor(path, s, job)
                if res.error:
                    self._unpublish(s, doc, "error", res.error)
                    db.set_status(self.conn, doc["id"], "error", error=res.error, engine=res.engine,
                                  duration_s=round(time.time() - t0, 1))
                    self._event("error", f"Erreur d'extraction : {doc['location']} — {res.error}", doc["id"])
                    return "error"
                text = clean_markdown(res.markdown or "", s.min_chars)
                if text is None:
                    self._unpublish(s, doc, "empty", EMPTY_MSG)
                    db.set_status(self.conn, doc["id"], "empty", error=EMPTY_MSG, engine=res.engine,
                                  duration_s=round(time.time() - t0, 1))
                    return "empty"
                prov = Provenance(title=doc["title"], filename=filename, location=doc["location"],
                                  doc_type=doc["doc_type"],
                                  modified=datetime.fromtimestamp(doc["modified"]) if doc["modified"] else None,
                                  client=doc["client"])
                from .render import render_docx
                out = job / "out.docx"
                render_docx(text, prov, out)
                relpath = safe_relpath(src["name"], doc["key"])
                try:
                    if doc.get("out_relpath") and doc["out_relpath"] != relpath:
                        self.destination(s).delete(doc["out_relpath"])
                    remote_id = self.destination(s).put(relpath, out)
                except Exception as e:  # noqa: BLE001
                    raise DestinationError(str(e), bool(getattr(e, "transient", False))) from e
                db.set_status(self.conn, doc["id"], "done", error=None, engine=res.engine + (
                    " (repli)" if res.fallback else ""), chars=len(text), out_relpath=relpath,
                              remote_id=remote_id, duration_s=round(time.time() - t0, 1))
                return "done"
        except DestinationError:
            raise
        except Exception as e:  # noqa: BLE001 — never kill the loop
            msg = f"{type(e).__name__}: {e}"
            db.set_status(self.conn, doc["id"], "error", error=msg, duration_s=round(time.time() - t0, 1))
            self._event("error", f"Erreur : {doc['location']} — {msg}", doc["id"])
            self.state["last_error"] = msg
            return "error"
        finally:
            self.state["current"] = None

    # ------------------------------------------------------------------ modes
    def _finish_batch(self, s: Settings) -> None:
        b = self.state["batch"] or {"started_at": time.time(), "files": 0, "bytes": 0, "errors": 0}
        b["ended_at"] = time.time()
        b["peak_rss_mb"] = _max_child_rss_mb()
        self.conn.execute(
            "INSERT INTO batches(started_at, ended_at, files, bytes, errors, peak_rss_mb) VALUES(?,?,?,?,?,?)",
            (b["started_at"], b["ended_at"], b["files"], b["bytes"], b["errors"], b["peak_rss_mb"]))
        self.conn.commit()
        save_settings(self.conn, self.settings().model_copy(update={"mode": "stop"}))
        self.state["last_batch"], self.state["batch"] = b, None
        if b["files"] == 0:
            self._event("info", "Benchmark : aucun document à traiter (tout est déjà publié, en erreur ou ignoré). "
                                "Mode repassé sur « stop ». Utilisez « Tout retraiter » pour refaire une mesure.")
            return
        self._event("info", f"Lot benchmark terminé : {b['files']} fichier(s), {b['bytes'] / MB:.1f} Mo, "
                            f"{b['errors']} erreur(s), {b['ended_at'] - b['started_at']:.0f} s, "
                            f"RAM max extraction {b['peak_rss_mb']} Mo. Mode repassé sur « stop ».")

    def sync_destination(self, s: Settings) -> None:
        """If the destination changed, unpublish from the old one and requeue published documents."""
        stored = get_kv(self.conn, DEST_KV)
        current = s.model_dump_json(include=DEST_FP_FIELDS)
        if stored is None:
            set_kv(self.conn, DEST_KV, current)
            return
        if stored == current:
            return
        old = Settings.model_validate({**s.model_dump(), **Settings.model_validate_json(stored).model_dump(
            include=DEST_FP_FIELDS)})
        docs = [dict(r) for r in self.conn.execute(
            "SELECT * FROM documents WHERE out_relpath IS NOT NULL").fetchall()]
        failures = 0
        if docs:
            try:
                old_dest = self.destination_factory(old)
            except Exception as e:  # noqa: BLE001
                old_dest, failures = None, len(docs)
                self._event("error", f"Ancienne destination inaccessible ({e}) : les documents déjà publiés "
                                     "doivent y être supprimés manuellement.")
            for d in docs:
                if old_dest is not None:
                    try:
                        old_dest.delete(d["out_relpath"])
                    except Exception as e:  # noqa: BLE001
                        failures += 1
                        self._event("error", f"Ancienne destination : suppression impossible de {d['out_relpath']} : {e}")
                self.conn.execute("UPDATE documents SET status='pending', out_relpath=NULL, remote_id=NULL, "
                                  "updated_at=? WHERE id=?", (time.time(), d["id"]))
            self.conn.commit()
        set_kv(self.conn, DEST_KV, current)
        self._dest = None
        self._event("info", f"Destination modifiée : {len(docs)} document(s) retiré(s) de l'ancienne destination "
                            f"({failures} échec(s)) et remis à publier.")

    def tick(self, now: datetime | None = None) -> bool:
        """One unit of work. Returns True when something was done."""
        with self.lock:
            s = self.settings()
            if s.mode == "stop":
                self.state["batch"] = None
                return False
            if s.mode == "night":
                local = now or datetime.now(ZoneInfo(s.timezone))
                if not in_night_window(local, s.night_start, s.night_end):
                    return False
            if time.time() < self.state.get("dest_retry_at", 0):
                return False
            self.sync_destination(s)
            if (self._scan_requested or self.state["last_scan"] is None
                    or time.time() - self.state["last_scan"] > s.rescan_minutes * 60):
                self.scan()
            if s.mode == "benchmark":
                if self.state["batch"] is None:
                    self.state["batch"] = {"started_at": time.time(), "files": 0, "bytes": 0, "errors": 0}
                b = self.state["batch"]
                if b["bytes"] >= s.benchmark_batch_mb * MB or (
                        s.benchmark_batch_files and b["files"] >= s.benchmark_batch_files):
                    self._finish_batch(s)
                    return False
            doc = self.next_pending()
            if doc is None:
                if s.mode == "benchmark":
                    self._finish_batch(s)
                return False
            try:
                status = self.process_one(doc)
            except DestinationError as e:
                if e.transient:
                    retry = time.time() + DEST_RETRY_MINUTES * 60
                    self.state["dest_retry_at"] = retry
                    msg = (f"SharePoint temporairement indisponible : {e} — nouvel essai automatique à "
                           f"{datetime.fromtimestamp(retry, ZoneInfo(s.timezone)):%H:%M}, sans perte de documents.")
                    self._event("info", msg, doc["id"])
                    self.state["last_error"] = msg
                    return False
                save_settings(self.conn, self.settings().model_copy(update={"mode": "stop"}))
                if self.state["batch"] is not None:
                    self._finish_batch(self.settings())
                msg = (f"Destination inaccessible : {e} — indexation mise en pause (mode « Arrêt »). "
                       "Corrigez la destination (Configuration → Tester la destination) puis relancez.")
                self._event("error", msg, doc["id"])
                self.state["last_error"] = msg
                return False
            if s.mode == "benchmark" and self.state["batch"] is not None:
                b = self.state["batch"]
                b["files"] += 1
                b["bytes"] += doc["size"] or 0
                b["errors"] += status == "error"
            return True

    def run(self, stop: threading.Event) -> None:
        self.workspace(self.settings()).purge()
        from . import __version__
        self._event("info", f"Service d'indexation démarré (version {__version__}).")
        while not stop.is_set():
            try:
                worked = self.tick()
            except Exception as e:  # noqa: BLE001
                self._event("error", f"Erreur inattendue de l'orchestrateur : {e}")
                worked = False
            if not worked:
                stop.wait(2 if self._scan_requested else 5)
