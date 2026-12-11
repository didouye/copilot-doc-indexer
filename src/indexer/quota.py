"""Bounded temporary workspace (quota in whole GB, minimum 1)."""
from __future__ import annotations

import os
import shutil
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import httpx

GB = 1024 ** 3


class QuotaExceeded(Exception):
    pass


class TempWorkspace:
    def __init__(self, root: Path, quota_gb: int):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.quota_gb = max(1, int(quota_gb))
        self.quota_bytes = self.quota_gb * GB

    def _msg(self) -> str:
        return f"trop volumineux pour le quota temporaire de {self.quota_gb} Go"

    def usage_bytes(self) -> int:
        total = 0
        for dirpath, _, files in os.walk(self.root):
            for f in files:
                try:
                    total += os.path.getsize(os.path.join(dirpath, f))
                except OSError:
                    pass
        return total

    def check_fits(self, size: int) -> None:
        if self.usage_bytes() + size > self.quota_bytes:
            raise QuotaExceeded(self._msg())

    @contextmanager
    def job_dir(self) -> Iterator[Path]:
        d = self.root / f"job-{uuid.uuid4().hex[:12]}"
        d.mkdir(parents=True)
        try:
            yield d
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def download(self, client: httpx.Client, url: str, dest: Path, **kw) -> Path:
        budget = self.quota_bytes - self.usage_bytes()
        written = 0
        try:
            with client.stream("GET", url, **kw) as resp:
                resp.raise_for_status()
                declared = int(resp.headers.get("content-length") or 0)
                if declared > budget:
                    raise QuotaExceeded(self._msg())
                with open(dest, "wb") as f:
                    for chunk in resp.iter_bytes():
                        written += len(chunk)
                        if written > budget:
                            raise QuotaExceeded(self._msg())
                        f.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return dest

    def purge(self) -> None:
        for p in self.root.iterdir():
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink(missing_ok=True)
