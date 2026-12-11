"""Container entry point."""
from __future__ import annotations

import logging
import os

import uvicorn

from .web.app import create_app


def main() -> None:
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    uvicorn.run(create_app(), host="0.0.0.0", port=int(os.environ.get("PORT", "8080")),
                proxy_headers=True, log_level="warning")


if __name__ == "__main__":
    main()
