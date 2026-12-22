"""Render cleaned Markdown into a DOCX that Copilot indexes, with a provenance header."""
from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import docx
from docx.shared import Pt

from .models import Provenance

# characters Word (XML 1.0) refuses: control chars except tab/newline/CR, surrogates, U+FFFE/U+FFFF
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def xml_safe(s: str | None) -> str | None:
    return _XML_BAD.sub(" ", s) if s else s

_HEADING = re.compile(r"^(#{1,6})\s+(.*)$")
_BULLET = re.compile(r"^\s*[-*+]\s+(.*)$")
_NUMBER = re.compile(r"^\s*\d+[.)]\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
_INLINE = re.compile(r"(\*\*|__|`)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")


def _clip(v: str | None, n: int = 255) -> str:
    """Word core properties are limited to 255 characters."""
    v = v or ""
    return v if len(v) <= n else v[: n - 1] + "…"


def provenance_lines(p: Provenance) -> list[str]:
    meta = [f"Type : {p.doc_type}"]
    if p.modified:
        meta.append(f"Modifié le : {p.modified:%Y-%m-%d}")
    if p.client:
        meta.append(f"Client : {p.client}")
    meta.append(f"Indexé le : {p.indexed_at:%Y-%m-%d}")
    return [
        f"Source : communiqué « {p.title} »" if p.doc_type.startswith("Communiqué") else f"Source : fichier « {p.filename} »",
        f"Emplacement : {p.location}",
        " · ".join(meta),
    ]


def _inline(text: str) -> str:
    text = _LINK.sub(r"\1 (\2)", text)
    return _INLINE.sub("", text).strip()


def _cells(row: str) -> list[str]:
    row = row.strip()
    if row.startswith("|"):
        row = row[1:]
    if row.endswith("|"):
        row = row[:-1]
    return [_inline(c) for c in row.split("|")]


def _add_table(document, rows: list[list[str]]) -> None:
    width = max(len(r) for r in rows)
    table = document.add_table(rows=len(rows), cols=width)
    table.style = "Table Grid"
    for i, r in enumerate(rows):
        for j in range(width):
            table.cell(i, j).text = r[j] if j < len(r) else ""


def render_docx(markdown: str, prov: Provenance, out: Path) -> None:
    markdown = xml_safe(markdown) or ""
    prov = dataclasses.replace(prov, title=xml_safe(prov.title), filename=xml_safe(prov.filename),
                               location=xml_safe(prov.location), doc_type=xml_safe(prov.doc_type),
                               client=xml_safe(prov.client))
    d = docx.Document()
    d.styles["Normal"].font.size = Pt(10)
    d.add_heading(prov.title, level=0)
    for line in provenance_lines(prov):
        d.add_paragraph(line)
    d.add_paragraph("---")

    table: list[list[str]] = []
    para: list[str] = []

    def flush_table():
        if table:
            _add_table(d, table)
            table.clear()

    def flush_para():
        if para:
            d.add_paragraph(_inline(" ".join(para)))
            para.clear()

    for line in markdown.splitlines():
        if line.lstrip().startswith("|"):
            flush_para()
            if not _TABLE_SEP.match(line):
                table.append(_cells(line))
            continue
        flush_table()
        if not line.strip():
            flush_para()
            continue
        if m := _HEADING.match(line):
            flush_para()
            d.add_heading(_inline(m.group(2)), level=min(len(m.group(1)), 9))
        elif m := _BULLET.match(line):
            flush_para()
            d.add_paragraph(_inline(m.group(1)), style="List Bullet")
        elif m := _NUMBER.match(line):
            flush_para()
            d.add_paragraph(_inline(m.group(1)), style="List Number")
        else:
            para.append(line.strip())
    flush_table()
    flush_para()

    cp = d.core_properties
    cp.title = _clip(prov.title)
    cp.subject = _clip(prov.location)
    cp.comments = _clip("\n".join(provenance_lines(prov)))
    cp.keywords = _clip(", ".join(x for x in (prov.client, prov.doc_type) if x))
    out.parent.mkdir(parents=True, exist_ok=True)
    d.save(out)
