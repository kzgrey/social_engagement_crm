from __future__ import annotations

import os


def main() -> None:
    host = os.environ.get("HOST", "0.0.0.0")
    port = os.environ.get("PORT", "8791")
    print(f"kass-ingestor configured on {host}:{port} (worker/API entrypoint)")


if __name__ == "__main__":
    main()
