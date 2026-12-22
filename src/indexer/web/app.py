"""Admin web UI (FastAPI + Jinja2)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import subprocess
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path

import psutil
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware

from .. import db
from ..extract.engines import docling_available
from ..orchestrator import MB, Orchestrator
from ..secrets import SecretBox
from ..settings import Settings, load_settings, save_settings
from ..sources.actusnews import DEFAULT_FIELDS, ActusnewsClient, ActusnewsConfig
from ..sources.feed import DEFAULT_MAP, FeedConfig, fetch_entries
from ..sources.nas import NasConfig, scan_nas
from . import auth

log = logging.getLogger("indexer.web")

PREVIEW_SYNC_WAIT = 2.0  # seconds the preview page waits for a NAS walk before showing live progress


class NasPreview:
    """Background walk of a NAS source for the preview page (cached while the config is unchanged)."""

    def __init__(self, key: str):
        self.key = key
        self.started = time.time()
        self.finished: float | None = None
        self.cancelled = False
        self.total = 0
        self.total_bytes = 0
        self.items: list = []
        self.error: str | None = None

HERE = Path(__file__).parent
WEAK_PASSWORDS = {"changez-moi", "changeme", "admin", "password", "motdepasse"}
PUBLIC = {"/healthz", "/login", "/setup"}
MODES = {"stop": "Arrêt", "benchmark": "Benchmark (un lot)", "night": "Nuit uniquement", "continuous": "Continu"}
STATUS_LABELS = {"pending": "À traiter", "done": "Publié", "error": "Erreur", "skipped": "Ignoré",
                 "empty": "Sans texte", "deleted": "Retiré"}


def _lines(v: str | None) -> list[str]:
    return [ln.strip() for ln in (v or "").splitlines() if ln.strip()]


def _fmt_ts(ts: float | None) -> str:
    return datetime.fromtimestamp(ts).strftime("%d/%m/%Y %H:%M:%S") if ts else "—"


def _fmt_size(n: float | None) -> str:
    n = float(n or 0)
    for unit in ("o", "Ko", "Mo", "Go"):
        if n < 1024 or unit == "Go":
            return f"{n:.0f} {unit}" if unit == "o" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def create_app(data_dir: Path | None = None, start_worker: bool = True) -> FastAPI:
    data_dir = Path(data_dir or os.environ.get("DATA_DIR", "/data"))
    data_dir.mkdir(parents=True, exist_ok=True)
    box = SecretBox(data_dir / "secret.key")
    conn = db.connect(data_dir / "app.db")
    env_pw = os.environ.get("ADMIN_PASSWORD", "")
    if env_pw and not auth.has_password(conn):
        if env_pw.lower() in WEAK_PASSWORDS or len(env_pw) < 8:
            db.log_event(conn, "error", "ADMIN_PASSWORD ignoré : valeur par défaut ou trop courte.")
        else:
            auth.set_password(conn, env_pw)
    orch = Orchestrator(data_dir, box)
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        thread = None
        if start_worker:
            thread = threading.Thread(target=orch.run, args=(stop,), daemon=True, name="orchestrator")
            thread.start()
        yield
        stop.set()

    app = FastAPI(title="Copilot Doc Indexer", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.conn, app.state.box, app.state.orch, app.state.data_dir = conn, box, orch, data_dir
    app.state.models_job = {"running": False, "message": ""}
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["ts"] = _fmt_ts
    templates.env.filters["size"] = _fmt_size
    import indexer as _pkg
    templates.env.globals["app_version"] = lambda: _pkg.__version__
    templates.env.globals.update(MODES=MODES, STATUS_LABELS=STATUS_LABELS, ACTUSNEWS_FIELDS=DEFAULT_FIELDS)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.exception_handler(Exception)
    async def server_error(request: Request, exc: Exception):
        """Show and log the cause instead of a bare "Internal Server Error"."""
        import traceback
        detail = f"{type(exc).__name__}: {exc}"
        tb = "".join(traceback.format_exception(exc))[-3000:]
        log.error("Erreur serveur sur %s : %s\n%s", request.url.path, detail, tb)
        try:
            db.log_event(conn, "error", f"Erreur serveur sur {request.url.path} : {detail}")
        except Exception:  # noqa: BLE001 — the database itself may be the problem
            pass
        from html import escape
        return HTMLResponse(
            f"<!doctype html><meta charset=utf-8><title>Erreur serveur</title>"
            f"<body style='font-family:system-ui;max-width:900px;margin:40px auto'>"
            f"<h1>Erreur serveur</h1><p>L'action <code>{escape(request.url.path)}</code> a échoué :</p>"
            f"<pre style='white-space:pre-wrap;background:#f4f4f4;padding:12px'>{escape(detail)}</pre>"
            f"<p>Cette erreur est enregistrée dans le journal. Copiez ce message pour le support.</p>"
            f"<details><summary>Détail technique</summary><pre style='font-size:12px'>{escape(tb)}</pre></details>"
            f"<p><a href='/'>← Tableau de bord</a></p></body>", status_code=500)

    @app.middleware("http")
    async def require_login(request: Request, call_next):
        path = request.url.path
        if path in PUBLIC or path.startswith("/static"):
            return await call_next(request)
        if not auth.has_password(conn):
            return RedirectResponse("/setup", 303)
        if not request.session.get("admin"):
            return RedirectResponse("/login", 303)
        return await call_next(request)

    session_secret = hashlib.sha256(b"session:" + box.key).hexdigest()
    app.add_middleware(SessionMiddleware, secret_key=session_secret, max_age=12 * 3600,
                       same_site="strict", session_cookie="indexer_session")

    def render(request: Request, name: str, status_code: int = 200, **ctx):
        ctx.setdefault("settings", load_settings(conn))
        return templates.TemplateResponse(request, name, ctx, status_code=status_code)

    # ------------------------------------------------------------- auth
    @app.get("/healthz")
    def healthz():
        import indexer
        return {"status": "ok", "version": indexer.__version__}

    @app.get("/setup", response_class=HTMLResponse)
    def setup_form(request: Request):
        if auth.has_password(conn):
            return RedirectResponse("/login", 303)
        return render(request, "setup.html")

    @app.post("/setup")
    async def setup(request: Request):
        if auth.has_password(conn):
            return RedirectResponse("/login", 303)
        f = await request.form()
        pw, confirm = str(f.get("password", "")), str(f.get("confirm", ""))
        if len(pw) < 8 or pw != confirm:
            return render(request, "setup.html", 400,
                          error="Le mot de passe doit faire au moins 8 caractères et être confirmé.")
        auth.set_password(conn, pw)
        request.session["admin"] = True
        return RedirectResponse("/", 303)

    @app.get("/login", response_class=HTMLResponse)
    def login_form(request: Request):
        return render(request, "login.html")

    @app.post("/login")
    async def login(request: Request):
        f = await request.form()
        if await run_in_threadpool(auth.check, conn, str(f.get("password", ""))):
            request.session["admin"] = True
            return RedirectResponse("/", 303)
        await asyncio.sleep(1)
        return render(request, "login.html", 401, error="Mot de passe incorrect.")

    @app.post("/password", response_class=HTMLResponse)
    async def change_password(request: Request):
        f = await request.form()
        pw, confirm = str(f.get("password", "")), str(f.get("confirm", ""))
        if not await run_in_threadpool(auth.check, conn, str(f.get("current", ""))):
            return render(request, "config.html", 400, **config_ctx(errors=["Mot de passe actuel incorrect."]))
        if len(pw) < 8 or pw != confirm or pw.lower() in WEAK_PASSWORDS:
            return render(request, "config.html", 400, **config_ctx(
                errors=["Le nouveau mot de passe doit faire au moins 8 caractères et être confirmé."]))
        await run_in_threadpool(auth.set_password, conn, pw)
        db.log_event(conn, "info", "Mot de passe administrateur modifié.")
        return render(request, "config.html", **config_ctx(password_changed=True))

    @app.get("/logout")
    def logout(request: Request):
        request.session.clear()
        return RedirectResponse("/login", 303)

    # --------------------------------------------------------- dashboard
    def status_ctx() -> dict:
        s = load_settings(conn)
        ws = orch.workspace(s)
        vm = psutil.virtual_memory()
        last_batch = conn.execute("SELECT * FROM batches ORDER BY id DESC LIMIT 1").fetchone()
        return dict(settings=s, counts=db.status_counts(conn), pending_bytes=db.pending_bytes(conn),
                    state=orch.state, ram_total=vm.total, ram_free=vm.available,
                    tmp_used=ws.usage_bytes(), tmp_quota=ws.quota_bytes,
                    last_batch=dict(last_batch) if last_batch else None,
                    docling_ok=docling_available(), now=time.time(), events=db.list_events(conn, limit=10))

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request):
        return render(request, "dashboard.html", **status_ctx())

    @app.get("/partials/status", response_class=HTMLResponse)
    def partial_status(request: Request):
        return render(request, "_status.html", **status_ctx())

    @app.post("/mode")
    async def set_mode(request: Request):
        f = await request.form()
        s = load_settings(conn)
        upd = {"mode": f.get("mode", s.mode)}
        if f.get("benchmark_batch_mb"):
            upd["benchmark_batch_mb"] = int(f["benchmark_batch_mb"])
        if f.get("benchmark_batch_files") not in (None, ""):
            upd["benchmark_batch_files"] = int(f["benchmark_batch_files"])
        try:
            save_settings(conn, Settings.model_validate({**s.model_dump(), **upd}))
        except (ValidationError, ValueError) as e:
            return render(request, "dashboard.html", 400, **status_ctx(), events=[], error=str(e))
        db.log_event(conn, "info", f"Mode changé : {MODES.get(str(upd['mode']), upd['mode'])}")
        return RedirectResponse("/", 303)

    @app.post("/scan")
    def scan_now():
        orch.request_scan()
        return RedirectResponse("/", 303)

    # --------------------------------------------------------- documents
    @app.get("/documents", response_class=HTMLResponse)
    def documents(request: Request, status: str = "", source: str = "", q: str = "", page: int = 1):
        where, args = [], []
        if status:
            where.append("d.status=?")
            args.append(status)
        if source:
            where.append("d.source_id=?")
            args.append(int(source))
        if q:
            where.append("(d.title LIKE ? OR d.location LIKE ? OR d.error LIKE ?)")
            args += [f"%{q}%"] * 3
        sql_where = (" WHERE " + " AND ".join(where)) if where else ""
        per = 50
        total = conn.execute(f"SELECT COUNT(*) FROM documents d{sql_where}", args).fetchone()[0]
        rows = conn.execute(
            f"SELECT d.*, s.name AS source_name FROM documents d LEFT JOIN sources s ON s.id=d.source_id"
            f"{sql_where} ORDER BY d.updated_at DESC LIMIT ? OFFSET ?", [*args, per, (page - 1) * per]
        ).fetchall()
        return render(request, "documents.html", rows=[dict(r) for r in rows], total=total, page=page,
                      pages=max(1, -(-total // per)), status=status, source=source, q=q,
                      sources=db.list_sources(conn), counts=db.status_counts(conn))

    @app.get("/documents/{doc_id}", response_class=HTMLResponse)
    def document(request: Request, doc_id: int):
        d = db.get_document(conn, doc_id)
        if not d:
            return RedirectResponse("/documents", 303)
        return render(request, "document.html", d=d, source=db.get_source(conn, d["source_id"]),
                      events=[e for e in db.list_events(conn, limit=2000) if e["document_id"] == doc_id][:20])

    @app.post("/documents/{doc_id}/retry")
    def retry(doc_id: int):
        conn.execute("UPDATE documents SET status='pending', error=NULL, updated_at=? WHERE id=?"
                     " AND status IN ('error', 'skipped', 'empty', 'done')", (time.time(), doc_id))
        conn.commit()
        return RedirectResponse(f"/documents/{doc_id}", 303)

    @app.post("/documents/retry-errors")
    def retry_errors():
        n = conn.execute("UPDATE documents SET status='pending', error=NULL, updated_at=? WHERE status='error'",
                         (time.time(),)).rowcount
        conn.commit()
        db.log_event(conn, "info", f"{n} document(s) en erreur remis à traiter.")
        return RedirectResponse("/documents?status=pending", 303)

    @app.post("/documents/requeue-all")
    def requeue_all():
        n = conn.execute("UPDATE documents SET status='pending', error=NULL, updated_at=? "
                         "WHERE status IN ('done','error','skipped','empty')", (time.time(),)).rowcount
        conn.commit()
        db.log_event(conn, "info", f"{n} document(s) remis à traiter (retraitement complet).")
        return RedirectResponse("/", 303)

    @app.get("/events", response_class=HTMLResponse)
    def events(request: Request, level: str = ""):
        return render(request, "events.html", events=db.list_events(conn, level or None, limit=500), level=level)

    # --------------------------------------------------------- config
    def config_ctx(**extra) -> dict:
        vm = psutil.virtual_memory()
        models_dir = data_dir / "models"
        models_size = sum(p.stat().st_size for p in models_dir.rglob("*") if p.is_file()) if models_dir.exists() else 0
        return dict(ram_total=vm.total, ram_free=vm.available, docling_ok=docling_available(),
                    models_size=models_size, models_job=app.state.models_job, **extra)

    @app.get("/config", response_class=HTMLResponse)
    def config_form(request: Request):
        return render(request, "config.html", **config_ctx())

    @app.post("/config")
    async def config_save(request: Request):
        f = await request.form()
        s = load_settings(conn)
        data = s.model_dump()
        for k in ("temp_quota_gb", "docling_min_free_ram_gb", "docling_threads", "extract_timeout_s",
                  "min_chars", "benchmark_batch_mb", "benchmark_batch_files", "night_start", "night_end", "rescan_minutes", "timezone",
                  "destination", "sp_tenant_id", "sp_client_id", "sp_site_url", "sp_library", "sp_folder"):
            if k in f:
                data[k] = str(f[k]).strip()
        for k in ("allowed_folder_names", "excludes", "extensions"):
            if k in f:
                data[k] = _lines(str(f[k]))
        data["docling_enabled"] = f.get("docling_enabled") == "on"
        if f.get("sp_client_secret"):
            data["sp_client_secret_enc"] = box.encrypt(str(f["sp_client_secret"]).strip())
        try:
            new = Settings.model_validate(data)
        except ValidationError as e:
            errors = [f"{'.'.join(map(str, err['loc']))} : {err['msg']}" for err in e.errors()]
            return render(request, "config.html", 400, **config_ctx(errors=errors))
        save_settings(conn, new)
        orch.request_scan()
        db.log_event(conn, "info", "Configuration enregistrée.")
        return render(request, "config.html", settings=new, **config_ctx(saved=True))

    @app.post("/config/test-destination", response_class=HTMLResponse)
    def test_destination(request: Request):
        s = load_settings(conn)
        try:
            from ..dest import build_destination
            msg, ok = build_destination(s, box, data_dir).test(), True
        except Exception as e:  # noqa: BLE001
            msg, ok = str(e), False
        return render(request, "config.html", **config_ctx(test_result=msg, test_ok=ok))

    @app.post("/config/docling-models")
    def download_models():
        job = app.state.models_job
        if job["running"] or not docling_available():
            return RedirectResponse("/config", 303)

        def run():
            job.update(running=True, message="Téléchargement en cours…")
            target = data_dir / "models"
            target.mkdir(parents=True, exist_ok=True)
            exe = shutil.which("docling-tools") or "docling-tools"
            try:
                p = subprocess.run([exe, "models", "download", "-o", str(target), "layout", "tableformer"],
                                   capture_output=True, text=True, timeout=3600)
                job["message"] = "Modèles téléchargés." if p.returncode == 0 else f"Échec : {p.stderr[-300:]}"
            except Exception as e:  # noqa: BLE001
                job["message"] = f"Échec : {e}"
            job["running"] = False
            db.log_event(conn, "info", f"Modèles Docling : {job['message']}")

        threading.Thread(target=run, daemon=True).start()
        return RedirectResponse("/config", 303)

    # --------------------------------------------------------- sources
    def nas_mounts() -> list[str]:
        root = Path(os.environ.get("NAS_ROOT", "/nas"))
        return sorted(str(p) for p in root.iterdir() if p.is_dir()) if root.is_dir() else []

    @app.get("/sources", response_class=HTMLResponse)
    def sources(request: Request):
        rows = db.list_sources(conn)
        counts = {r["source_id"]: dict(r) for r in conn.execute(
            "SELECT source_id, SUM(status='done') done, SUM(status='pending') pending, SUM(status='error') errors,"
            " COUNT(*) total FROM documents WHERE status!='deleted' GROUP BY source_id")}
        return render(request, "sources.html", sources=rows, counts=counts)

    def source_from_form(kind: str, f, existing: dict | None) -> tuple[str, bool, dict]:
        name = str(f.get("name", "")).strip()
        enabled = f.get("enabled") == "on"
        if not name:
            raise ValueError("Le nom est obligatoire.")
        if kind == "nas":
            allowed = _lines(str(f.get("allowed_names", "")))
            cfg = NasConfig(mount_path=str(f.get("mount_path", "")).strip(),
                            display_prefix=str(f.get("display_prefix", "")).strip(),
                            policy=str(f.get("policy", "all")), depth=int(f.get("depth") or 2),
                            allowed_names=allowed or None,
                            extensions=[e for e in str(f.get("extensions", "")).replace(",", " ").split()])
            if not cfg.mount_path:
                raise ValueError("Le dossier est obligatoire.")
            return name, enabled, cfg.model_dump()
        old_key = (existing or {}).get("config", {}).get("api_key_enc", "")
        key = str(f.get("api_key", "")).strip()
        if kind == "actusnews":
            acfg = ActusnewsConfig(
                base_url=str(f.get("base_url", "")).strip() or "https://api.actusnews.com",
                api_key_enc=box.encrypt(key) if key else old_key,
                lang=str(f.get("lang", "")).strip() if f.get("lang") in ("fr", "en") else "",
                files_mode=str(f.get("files_mode") or "auto"),
                history_from_year=int(f.get("history_from_year") or 0),
                fields={k: str(f.get(f"f_{k}", "")).strip() or v for k, v in DEFAULT_FIELDS.items()})
            if not acfg.api_key_enc:
                raise ValueError("La clé API Actusnews est obligatoire.")
            return name, enabled, acfg.model_dump()
        extra = {}
        for ln in _lines(str(f.get("extra_params", ""))):
            if "=" in ln:
                k, v = ln.split("=", 1)
                extra[k.strip()] = v.strip()
        cfg = FeedConfig(
            url=str(f.get("url", "")).strip(), format=str(f.get("format", "json")),
            auth_mode=str(f.get("auth_mode", "header")), auth_name=str(f.get("auth_name", "")).strip() or "X-API-KEY",
            api_key_enc=box.encrypt(key) if key else old_key, items_path=str(f.get("items_path", "")).strip(),
            field_map={k: str(f.get(f"f_{k}", v)).strip() or v for k, v in DEFAULT_MAP.items()},
            page_param=str(f.get("page_param", "")).strip(), limit_param=str(f.get("limit_param", "")).strip(),
            limit=int(f.get("limit") or 100), max_pages=int(f.get("max_pages") or 50),
            since=str(f.get("since", "")).strip(), extra_params=extra)
        if not cfg.url:
            raise ValueError("L'URL est obligatoire.")
        return name, enabled, cfg.model_dump()

    @app.get("/sources/new", response_class=HTMLResponse)
    def source_new(request: Request, kind: str = "nas"):
        return render(request, "source_form.html", kind=kind, src=None, mounts=nas_mounts(), field_map=DEFAULT_MAP)

    @app.post("/sources/new")
    async def source_create(request: Request, kind: str = "nas"):
        f = await request.form()
        try:
            name, enabled, cfg = source_from_form(kind, f, None)
            sid = db.save_source(conn, kind, name, enabled, cfg)
        except Exception as e:  # noqa: BLE001
            return render(request, "source_form.html", 400, kind=kind, src=None, mounts=nas_mounts(),
                          field_map=DEFAULT_MAP, error=str(e), form=dict(f))
        db.log_event(conn, "info", f"Source « {name} » créée.")
        orch.request_scan()
        return RedirectResponse(f"/sources/{sid}/preview", 303)

    @app.get("/sources/{sid}", response_class=HTMLResponse)
    def source_edit(request: Request, sid: int):
        src = db.get_source(conn, sid)
        if not src:
            return RedirectResponse("/sources", 303)
        return render(request, "source_form.html", kind=src["kind"], src=src, mounts=nas_mounts(),
                      field_map=src["config"].get("field_map", DEFAULT_MAP))

    @app.post("/sources/{sid}")
    async def source_update(request: Request, sid: int):
        src = db.get_source(conn, sid)
        if not src:
            return RedirectResponse("/sources", 303)
        f = await request.form()
        try:
            name, enabled, cfg = source_from_form(src["kind"], f, src)
            db.save_source(conn, src["kind"], name, enabled, cfg, source_id=sid)
        except Exception as e:  # noqa: BLE001
            return render(request, "source_form.html", 400, kind=src["kind"], src=src, mounts=nas_mounts(),
                          field_map=DEFAULT_MAP, error=str(e))
        db.log_event(conn, "info", f"Source « {name} » modifiée.")
        orch.source_changed(sid)
        return RedirectResponse("/sources", 303)

    @app.post("/sources/{sid}/delete")
    def source_delete(sid: int):
        src = db.get_source(conn, sid)
        if src:
            db.delete_source(conn, sid)
            db.log_event(conn, "info", f"Source « {src['name']} » supprimée : ses documents seront retirés.")
            orch.request_scan()
        return RedirectResponse("/sources", 303)

    previews: dict[int, NasPreview] = {}
    previews_lock = threading.Lock()

    def nas_preview_job(sid: int, src: dict, refresh: bool) -> NasPreview:
        s = load_settings(conn)
        cfg = NasConfig(**src["config"])
        key = hashlib.sha256(json.dumps([cfg.model_dump(), s.extensions, s.excludes, s.allowed_folder_names],
                                        sort_keys=True, default=str).encode()).hexdigest()
        with previews_lock:
            job = previews.get(sid)
            if job and job.key == key and not refresh:
                return job
            if job:
                job.cancelled = True
            job = previews[sid] = NasPreview(key)

        def run():
            try:
                if not Path(cfg.mount_path).is_dir():
                    job.error = f"Dossier introuvable dans le conteneur : {cfg.mount_path}"
                    return
                for it in scan_nas(sid, cfg, s):
                    if job.cancelled:
                        return
                    job.total += 1
                    job.total_bytes += it.size
                    if len(job.items) < 200:
                        job.items.append(it)
            except Exception as e:  # noqa: BLE001
                job.error = str(e)
            finally:
                job.finished = time.time()

        threading.Thread(target=run, daemon=True, name=f"preview-{sid}").start()
        return job

    def nas_preview_ctx(src: dict, job: NasPreview) -> dict:
        return dict(src=src, job=job, items=list(job.items), total=job.total, total_bytes=job.total_bytes,
                    error=job.error, elapsed=(job.finished or time.time()) - job.started)

    @app.get("/sources/{sid}/preview/status", response_class=HTMLResponse)
    def source_preview_status(request: Request, sid: int):
        src = db.get_source(conn, sid)
        job = previews.get(sid)
        if not src or src["kind"] != "nas" or not job:
            return HTMLResponse("")
        return render(request, "_preview_nas.html", **nas_preview_ctx(src, job))

    @app.get("/sources/{sid}/preview", response_class=HTMLResponse)
    def source_preview(request: Request, sid: int, refresh: int = 0):
        src = db.get_source(conn, sid)
        if not src:
            return RedirectResponse("/sources", 303)
        if src["kind"] == "nas":
            try:
                job = nas_preview_job(sid, src, bool(refresh))
            except (ValidationError, ValueError) as e:
                return render(request, "preview.html", src=src, items=[], total=0, total_bytes=0,
                              error=str(e), sample=None, years=[])
            deadline = time.time() + PREVIEW_SYNC_WAIT
            while not job.finished and time.time() < deadline:
                time.sleep(0.05)
            return render(request, "preview.html", **nas_preview_ctx(src, job), sample=None, years=[])
        items, error, total, total_bytes = [], None, 0, 0
        sample, years = None, []
        try:
            if src["kind"] == "actusnews":
                cli = ActusnewsClient(ActusnewsConfig(**src["config"]), box, orch.http)
                items, raw, years = cli.preview(sid)
                sample = json.dumps(raw, ensure_ascii=False, indent=2)[:6000] if raw else None
                total, total_bytes = len(items), sum(i.size for i in items)
            else:
                all_items = fetch_entries(sid, FeedConfig(**src["config"]), box, orch.http)
                total, total_bytes, items = len(all_items), sum(i.size for i in all_items), all_items[:10]
        except Exception as e:  # noqa: BLE001
            error = str(e)
        return render(request, "preview.html", src=src, items=items, total=total, total_bytes=total_bytes,
                      error=error, sample=sample, years=years)

    return app
