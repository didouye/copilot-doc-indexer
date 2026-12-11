"""Subprocess entry point: python -m indexer.extract.worker <engine> <path> <out_md> <threads>"""
from __future__ import annotations

import sys
from pathlib import Path


def main(argv: list[str]) -> int:
    engine, path, out, threads = argv[1], Path(argv[2]), Path(argv[3]), int(argv[4])
    try:
        from .engines import convert
        md = convert(engine, path, threads)
    except Exception as e:  # noqa: BLE001 — reported to parent
        print(f"ERROR: {type(e).__name__}: {e}"[:2000], file=sys.stderr)
        return 2
    out.write_text(md, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
