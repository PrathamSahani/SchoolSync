import os
from contextlib import contextmanager

import psycopg


def database_url() -> str:
    return os.environ.get("DATABASE_URL", "")


@contextmanager
def connection():
    url = database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    with psycopg.connect(url) as conn:
        yield conn
