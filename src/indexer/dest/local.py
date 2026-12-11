"""Write prepared documents to a local folder (tests, or SharePoint sync client)."""
from __future__ import annotations

import shutil
from pathlib import Path


class LocalDestination:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def _target(self, relpath: str) -> Path:
        target = (self.root / relpath).resolve()
        if not target.is_relative_to(self.root):
            raise ValueError(f"chemin hors destination : {relpath}")
        return target

    def put(self, relpath: str, file: Path) -> str:
        target = self._target(relpath)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, target)
        return str(target)

    def delete(self, relpath: str) -> None:
        target = self._target(relpath)
        target.unlink(missing_ok=True)
        # remove now-empty parent folders
        parent = target.parent
        while parent != self.root and parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
            parent = parent.parent

    def test(self) -> str:
        probe = self.root / ".write-test"
        probe.write_text("ok")
        probe.unlink()
        return f"Dossier local accessible en écriture : {self.root}"
