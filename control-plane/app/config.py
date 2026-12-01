import os

DEFAULT_DATABASE_URL = "postgresql+psycopg://redline:redline@localhost:5432/redline"

DATABASE_URL: str = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)

# How long a high-risk action waits for a human before it is denied automatically.
APPROVAL_TIMEOUT_SECONDS: int = int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "20"))

# Browser origins allowed to call the API (comma-separated), e.g. the Firebase
# Hosting URLs. Empty = no cross-origin access (same-origin and local dev only).
CORS_ORIGINS: list[str] = [
    origin.strip() for origin in os.environ.get("CORS_ORIGINS", "").split(",") if origin.strip()
]
