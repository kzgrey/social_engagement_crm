from __future__ import annotations

import os

from kass_contracts import load_repo_env


def main() -> None:
    load_repo_env()
    host = os.environ.get("HOST", "0.0.0.0")
    port = os.environ.get("PORT", "8793")
    print(f"kass-publisher configured on {host}:{port} (worker/API entrypoint)")


if __name__ == "__main__":
    main()
