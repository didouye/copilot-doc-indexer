"""Make extracted Markdown compact and AI-friendly."""
from __future__ import annotations

import re
import unicodedata
from collections import Counter

_IMAGE = re.compile(r"<!--\s*image\s*-->", re.I)
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_EMPTY_ROW = re.compile(r"^\s*\|(\s*\|)+\s*$")
_SPACES = re.compile(r"[ \t]+")
REPEAT_MAX_LEN = 80
REPEAT_MIN_COUNT = 3


def clean_markdown(md: str, min_chars: int = 50) -> str | None:
    text = unicodedata.normalize("NFC", md).replace(" ", " ").replace(" ", " ")
    text = _IMAGE.sub("", text)
    lines = [_SPACES.sub(" ", ln).rstrip() for ln in text.splitlines()]

    def is_table(ln: str) -> bool:
        return ln.lstrip().startswith("|")

    counts = Counter(ln.strip() for ln in lines if ln.strip() and not is_table(ln))
    repeated = {ln for ln, n in counts.items()
                if n >= REPEAT_MIN_COUNT and len(ln) <= REPEAT_MAX_LEN and not ln.startswith("#")}

    out: list[str] = []
    for ln in lines:
        s = ln.strip()
        if s in repeated:
            continue
        if _EMPTY_ROW.match(ln):
            continue
        out.append(ln)

    # a table separator left with no header row above it is noise
    cleaned: list[str] = []
    for ln in out:
        if _TABLE_SEP.match(ln) and (not cleaned or not is_table(cleaned[-1])):
            continue
        cleaned.append(ln)

    result = re.sub(r"\n{3,}", "\n\n", "\n".join(cleaned)).strip()
    return result if len(result) >= min_chars else None
