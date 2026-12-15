from pathlib import PurePosixPath

import pytest

from indexer.settings import Settings
from indexer.sources.nas import NasConfig, is_allowed, normalize_name, scan_nas

FILES = [
    "ClientA/Communiqués/a.pdf",
    "ClientA/Confidentiel/b.pdf",
    "ClientA/a.pdf",
    "ClientB/communiques/sub/c.docx",
    "ClientA/Communiqués/v.mp4",
    "@eaDir/x.pdf",
    "ClientA/Communiqués/~$lock.docx",
    "ClientA/Communiqués/.hidden.pdf",
]


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "clients"
    for f in FILES:
        p = root / f
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x" * 10)
    return root


def keys(items):
    return {i.key for i in items}


def test_normalize_name():
    assert normalize_name("  Communiqués ") == normalize_name("COMMUNIQUES")


def test_whitelist(tree):
    cfg = NasConfig(mount_path=str(tree), display_prefix=r"\\NAS\clients", policy="whitelist", depth=2)
    s = Settings(allowed_folder_names=["Communiqués"])
    items = list(scan_nas(1, cfg, s))
    assert keys(items) == {"ClientA/Communiqués/a.pdf", "ClientB/communiques/sub/c.docx"}
    a = next(i for i in items if i.key.endswith("a.pdf"))
    assert a.location == r"\\NAS\clients\ClientA\Communiqués\a.pdf"
    assert a.client == "ClientA"
    assert a.doc_type == "PDF"
    assert a.local_path == tree / "ClientA/Communiqués/a.pdf"
    assert a.version.startswith("10:")


def test_whitelist_source_override(tree):
    cfg = NasConfig(mount_path=str(tree), display_prefix="/nas/clients", policy="whitelist",
                    allowed_names=["Confidentiel"])
    s = Settings(allowed_folder_names=["Communiqués"])
    assert keys(scan_nas(1, cfg, s)) == {"ClientA/Confidentiel/b.pdf"}


def test_whitelist_empty_list_indexes_nothing(tree):
    cfg = NasConfig(mount_path=str(tree), display_prefix="/x", policy="whitelist")
    assert keys(scan_nas(1, cfg, Settings())) == set()


def test_policy_all(tree):
    cfg = NasConfig(mount_path=str(tree), display_prefix="/volume1/clients", policy="all")
    got = keys(scan_nas(1, cfg, Settings()))
    assert got == {"ClientA/Communiqués/a.pdf", "ClientA/Confidentiel/b.pdf", "ClientA/a.pdf",
                   "ClientB/communiques/sub/c.docx"}
    item = next(i for i in scan_nas(1, cfg, Settings()) if i.key == "ClientA/a.pdf")
    assert item.location == "/volume1/clients/ClientA/a.pdf"
    assert item.client is None


def test_is_allowed_depth():
    cfg = NasConfig(mount_path="/x", display_prefix="/x", policy="whitelist", depth=1)
    s = Settings(allowed_folder_names=["Public"])
    assert is_allowed(PurePosixPath("public/doc.pdf"), cfg, s)
    assert not is_allowed(PurePosixPath("doc.pdf"), cfg, s)
    assert not is_allowed(PurePosixPath("private/public/doc.pdf"), cfg, s)


def test_source_extensions_override_global(tree):
    s = Settings()
    cfg = NasConfig(mount_path=str(tree), extensions=["PDF", ".pdf "])
    got = keys(scan_nas(1, cfg, s))
    assert "ClientA/Communiqués/a.pdf" in got
    assert not any(k.endswith(".docx") for k in got)
    # empty → global list
    assert any(k.endswith(".docx") for k in keys(scan_nas(1, NasConfig(mount_path=str(tree)), s)))
