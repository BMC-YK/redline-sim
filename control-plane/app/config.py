import os

DEFAULT_DATABASE_URL = "postgresql+psycopg://redline:redline@localhost:5432/redline"

DATABASE_URL: str = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)

# How long a high-risk action waits for a human before it is denied automatically.
APPROVAL_TIMEOUT_SECONDS: int = int(os.environ.get("APPROVAL_TIMEOUT_SECONDS", "120"))
