"""NAS source: folder rules (whitelist by folder name at a given depth) and scanning."""
from __future__ import annotations

import fnmatch
import os
import unicodedata
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Iterator, Literal

from pydantic import BaseModel, Field, field_validator

from ..models import SourceItem
from ..settings import Settings

DOC_TYPES = {"pdf": "PDF", "docx": "Word", "pptx": "PowerPoint", "xlsx": "Excel",
             "txt": "Texte", "md": "Markdown", "html": "HTML", "htm": "HTML"}


class NasScanError(Exception):
    """Part of the tree could not be read: the scan result is incomplete."""


class NasConfig(BaseModel):
    mount_path: str
    display_prefix: str = ""
    policy: Literal["all", "whitelist"] = "all"
    depth: int = Field(2, ge=1, le=10)
    allowed_names: list[str] | None = None  # None → global list from Settings
    extensions: list[str] = []  # empty → global list from Settings

    @field_validator("extensions")
    @classmethod
    def _norm_ext(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for e in v:
            e = e.strip().lstrip(".").lower()
            if e and e not in out:
                out.append(e)
        return out


def normalize_name(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.strip())
    return "".join(c for c in s if not unicodedata.combining(c)).casefold()


def _excluded(rel: PurePosixPath, patterns: list[str]) -> bool:
    path = rel.as_posix()
    for pat in patterns:
        if fnmatch.fnmatchcase(path, pat):
            return True
        # "**/x" must also match at the root level
        if pat.startswith("**/") and fnmatch.fnmatchcase(path, pat[3:]):
            return True
        # pattern on a single segment (e.g. "**/.*") matched against every segment
        if pat.startswith("**/") and "/" not in pat[3:].rstrip("/*"):
            seg_pat = pat[3:].removesuffix("/**")
            if any(fnmatch.fnmatchcase(part, seg_pat) for part in rel.parts):
                return True
    return False


def _allowed_names(cfg: NasConfig, settings: Settings) -> set[str]:
    names = cfg.allowed_names if cfg.allowed_names is not None else settings.allowed_folder_names
    return {normalize_name(n) for n in names if n.strip()}


def is_allowed(rel: PurePosixPath, cfg: NasConfig, settings: Settings) -> bool:
    ext = rel.suffix.lower().lstrip(".")
    if ext not in (cfg.extensions or settings.extensions):
        return False
    if _excluded(rel, settings.excludes):
        return False
    if cfg.policy == "whitelist":
        if len(rel.parts) <= cfg.depth:
            return False
        return normalize_name(rel.parts[cfg.depth - 1]) in _allowed_names(cfg, settings)
    return True


def _dir_may_contain(rel_dir: PurePosixPath, cfg: NasConfig, names: set[str], settings: Settings) -> bool:
    if rel_dir.parts and _excluded(rel_dir, settings.excludes):
        return False
    if cfg.policy != "whitelist":
        return True
    if len(rel_dir.parts) >= cfg.depth:
        return normalize_name(rel_dir.parts[cfg.depth - 1]) in names
    return True


def display_location(prefix: str, rel: PurePosixPath) -> str:
    if not prefix:
        return rel.as_posix()
    sep = "\\" if "\\" in prefix else "/"
    return prefix.rstrip("\\/") + sep + sep.join(rel.parts)


def scan_nas(source_id: int, cfg: NasConfig, settings: Settings) -> Iterator[SourceItem]:
    root = Path(cfg.mount_path)
    names = _allowed_names(cfg, settings)
    if cfg.policy == "whitelist" and not names:
        return
    errors: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda e: errors.append(str(e))):
        rel_dir = PurePosixPath(Path(dirpath).relative_to(root).as_posix())
        if rel_dir == PurePosixPath("."):
            rel_dir = PurePosixPath()
        dirnames[:] = sorted(d for d in dirnames
                             if _dir_may_contain(rel_dir / d, cfg, names, settings))
        for fn in sorted(filenames):
            rel = rel_dir / fn
            if not is_allowed(rel, cfg, settings):
                continue
            full = root / rel
            try:
                st = full.stat()
            except OSError as e:
                errors.append(str(e))
                continue
            ext = rel.suffix.lower().lstrip(".")
            yield SourceItem(
                source_id=source_id,
                key=rel.as_posix(),
                title=full.stem,
                location=display_location(cfg.display_prefix, rel),
                doc_type=DOC_TYPES.get(ext, ext.upper()),
                size=st.st_size,
                version=f"{st.st_size}:{int(st.st_mtime)}",
                local_path=full,
                client=rel.parts[0] if cfg.policy == "whitelist" and cfg.depth >= 2 else None,
                modified=datetime.fromtimestamp(st.st_mtime),
            )
    if errors:
        raise NasScanError(f"{len(errors)} élément(s) illisible(s), ex. : {errors[0]}")
