"""Placeholder load generator pinging only the health api for now.

Pings the storefront every few seconds so you can see traffic in
`docker compose logs loadgen`.
"""

import os
import time
import urllib.request

STOREFRONT_URL = os.environ.get("STOREFRONT_URL", "http://storefront:8000")
INTERVAL_SECONDS = 5


def main() -> None:
    while True:
        try:
            with urllib.request.urlopen(f"{STOREFRONT_URL}/health", timeout=3) as resp:
                print(f"loadgen: storefront /health -> {resp.status}")
        except Exception as exc:
            print(f"loadgen: request failed: {exc}")
        time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
