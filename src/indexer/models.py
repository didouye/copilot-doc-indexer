"""Shared dataclasses."""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


@dataclass
class SourceItem:
    """One indexable document discovered in a source."""

    source_id: int
    key: str  # unique within the source (relative path or feed id)
    title: str
    location: str  # human-facing origin: NAS path or URL
    doc_type: str
    size: int
    version: str  # changes whenever content changes
    local_path: Path | None = None
    inline_html: str | None = None
    url: str | None = None
    client: str | None = None
    modified: datetime | None = None


@dataclass
class Provenance:
    title: str
    filename: str
    location: str
    doc_type: str
    modified: datetime | None = None
    client: str | None = None
    indexed_at: datetime = field(default_factory=datetime.now)


@dataclass
class ExtractResult:
    markdown: str | None
    engine: str
    error: str | None = None
    fallback: bool = False
