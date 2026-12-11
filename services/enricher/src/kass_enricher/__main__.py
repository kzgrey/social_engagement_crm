from __future__ import annotations

import os

import uvicorn

from kass_contracts import load_repo_env
from kass_enricher.app import create_app


def main() -> None:
    load_repo_env()
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8792"))
    app = create_app()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
