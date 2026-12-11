"""Application settings, persisted as JSON in SQLite and edited from the web UI."""
from __future__ import annotations

import json
import re
import sqlite3
from typing import Literal

from pydantic import BaseModel, Field, field_validator

DEFAULT_EXTENSIONS = ["pdf", "docx", "pptx", "xlsx", "txt", "md", "html", "htm"]
DEFAULT_EXCLUDES = ["**/@eaDir/**", "**/#recycle/**", "**/~$*", "**/.*"]
DEFAULT_ALLOWED: list[str] = []  # whitelist vide = rien d indexé (sécurité)

Mode = Literal["stop", "benchmark", "night", "continuous"]
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class Settings(BaseModel):
    mode: Mode = "stop"
    allowed_folder_names: list[str] = Field(default_factory=lambda: list(DEFAULT_ALLOWED))
    excludes: list[str] = Field(default_factory=lambda: list(DEFAULT_EXCLUDES))
    extensions: list[str] = Field(default_factory=lambda: list(DEFAULT_EXTENSIONS))
    temp_quota_gb: int = Field(1, ge=1)
    docling_enabled: bool = False
    docling_min_free_ram_gb: float = Field(4.0, ge=0)
    docling_threads: int = Field(4, ge=1, le=16)
    extract_timeout_s: float = Field(600, gt=0)
    min_chars: int = Field(50, ge=0)
    benchmark_batch_mb: int = Field(200, ge=1)
    benchmark_batch_files: int = Field(100, ge=0)  # 0 = no file-count limit
    night_start: str = "22:00"
    night_end: str = "06:00"
    timezone: str = "Europe/Paris"
    rescan_minutes: int = Field(60, ge=1)
    destination: Literal["local", "sharepoint"] = "local"
    sp_tenant_id: str = ""
    sp_client_id: str = ""
    sp_client_secret_enc: str = ""
    sp_site_url: str = ""
    sp_library: str = "Documents"
    sp_folder: str = "Copilot"

    @field_validator("night_start", "night_end")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not _HHMM.match(v):
            raise ValueError("format attendu HH:MM")
        return v

    @field_validator("timezone")
    @classmethod
    def _tz(cls, v: str) -> str:
        from zoneinfo import ZoneInfo
        try:
            ZoneInfo(v)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"fuseau horaire inconnu : {v}") from e
        return v

    @field_validator("extensions")
    @classmethod
    def _exts(cls, v: list[str]) -> list[str]:
        return [e.strip().lower().lstrip(".") for e in v if e.strip()]


def load_settings(conn: sqlite3.Connection) -> Settings:
    row = conn.execute("SELECT value FROM settings WHERE key='main'").fetchone()
    return Settings.model_validate(json.loads(row[0])) if row else Settings()


def save_settings(conn: sqlite3.Connection, s: Settings) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES('main', ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (s.model_dump_json(),),
    )
    conn.commit()


def get_kv(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else None


def set_kv(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )
    conn.commit()
