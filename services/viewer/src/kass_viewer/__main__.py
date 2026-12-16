from __future__ import annotations

import os

import uvicorn

from kass_contracts import load_repo_env
from kass_viewer.app import create_app


def main() -> None:
    load_repo_env()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", os.environ.get("VIEWER_PORT", "8794")))
    uvicorn.run(create_app(), host=host, port=port)


if __name__ == "__main__":
    main()
