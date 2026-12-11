"""Destinations where prepared documents are published."""
from __future__ import annotations

from pathlib import Path
from typing import Protocol

from ..secrets import SecretBox
from ..settings import Settings


class Destination(Protocol):
    def put(self, relpath: str, file: Path) -> str: ...
    def delete(self, relpath: str) -> None: ...
    def test(self) -> str: ...


def build_destination(settings: Settings, secret_box: SecretBox, data_dir: Path) -> Destination:
    if settings.destination == "sharepoint":
        from .sharepoint import SharePointDestination
        missing = [n for n, v in (("tenant", settings.sp_tenant_id), ("client id", settings.sp_client_id),
                                  ("secret", settings.sp_client_secret_enc), ("site", settings.sp_site_url))
                   if not v]
        if missing:
            raise RuntimeError("Configuration SharePoint incomplète : " + ", ".join(missing))
        return SharePointDestination(settings.sp_tenant_id, settings.sp_client_id,
                                     secret_box.decrypt(settings.sp_client_secret_enc),
                                     settings.sp_site_url, settings.sp_library, settings.sp_folder)
    from .local import LocalDestination
    return LocalDestination(Path(data_dir) / "output")
