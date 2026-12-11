"""Encryption at rest for secrets (API keys, Entra client secret)."""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.fernet import Fernet


class SecretBox:
    def __init__(self, key_path: Path):
        key_path = Path(key_path)
        if not key_path.exists():
            key_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(Fernet.generate_key())
        self.key = key_path.read_bytes().strip()
        self._f = Fernet(self.key)

    def encrypt(self, value: str) -> str:
        return self._f.encrypt(value.encode()).decode() if value else ""

    def decrypt(self, token: str) -> str:
        return self._f.decrypt(token.encode()).decode() if token else ""
