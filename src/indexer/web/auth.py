"""Single admin password (scrypt hash stored in the settings table)."""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import sqlite3

from ..settings import get_kv, set_kv

KEY = "admin_password"


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=2 ** 14, r=8, p=1)
    return "scrypt$" + base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def verify_password(password: str, stored: str) -> bool:
    try:
        _, salt_b64, h_b64 = stored.split("$")
        h = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt_b64), n=2 ** 14, r=8, p=1)
        return hmac.compare_digest(h, base64.b64decode(h_b64))
    except Exception:  # noqa: BLE001
        return False


def has_password(conn: sqlite3.Connection) -> bool:
    return get_kv(conn, KEY) is not None


def set_password(conn: sqlite3.Connection, password: str) -> None:
    set_kv(conn, KEY, hash_password(password))


def check(conn: sqlite3.Connection, password: str) -> bool:
    stored = get_kv(conn, KEY)
    return bool(stored) and verify_password(password, stored)
