import os

DEFAULT_DATABASE_URL = "postgresql+psycopg://redline:redline@localhost:5432/redline"

DATABASE_URL: str = os.environ.get("DATABASE_URL", DEFAULT_DATABASE_URL)
