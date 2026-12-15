"""Load SchoolSync raw rows into PostgreSQL.

    python seed/load_seed.py            # term 1: seed/*.sql.gz
    python seed/load_seed.py --term 2   # term 2: seed/term_2/*.sql.gz (new rows arrive)

Reads DATABASE_URL from the environment (for example postgresql://user:pass@localhost:5432/schoolsync).
Creates the raw_records table and its index if they don't exist, then loads each file.
Running it again is safe: rows from a source file that is already loaded are replaced, not duplicated.

Needs: Python 3.11+, psycopg 3 (pip install "psycopg[binary]>=3.1").
Don't change this file; your service reads raw_records as it is.
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import sys
import time
from pathlib import Path

import psycopg

HERE = Path(__file__).resolve().parent
HEADER = "COPY raw_records (tenant_id, dataset, source_file, source_row, row_data) FROM stdin;"

DDL = """
CREATE TABLE IF NOT EXISTS raw_records (
    id           BIGSERIAL PRIMARY KEY,
    tenant_id    TEXT        NOT NULL,
    dataset      TEXT        NOT NULL,
    source_file  TEXT        NOT NULL,
    source_row   INTEGER     NOT NULL,
    row_data     JSONB       NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS raw_records_tenant_dataset_idx
    ON raw_records (tenant_id, dataset, source_file, source_row);
"""


def read_copy_block(path: Path) -> list[str]:
    """Return the data lines of the single COPY block in a .sql.gz seed file."""
    lines = gzip.open(path, "rt", encoding="utf-8").read().split("\n")
    try:
        start = lines.index(HEADER) + 1
        end = lines.index("\\.", start)
    except ValueError:
        sys.exit(f"{path.name}: not a SchoolSync seed file")
    return lines[start:end]


def load_file(conn: psycopg.Connection, path: Path) -> None:
    rows = read_copy_block(path)
    keys = sorted({tuple(line.split("\t", 3)[:3]) for line in rows})
    t0 = time.time()
    with conn.transaction():
        with conn.cursor() as cur:
            for tenant, dataset, source_file in keys:
                cur.execute(
                    "DELETE FROM raw_records WHERE tenant_id = %s AND dataset = %s AND source_file = %s",
                    (tenant, dataset, source_file),
                )
            with cur.copy("COPY raw_records (tenant_id, dataset, source_file, source_row, row_data) FROM STDIN") as cp:
                for line in rows:
                    cp.write(line + "\n")
    print(f"  {path.relative_to(HERE.parent)}: {len(rows):,} rows from {len(keys)} source files ({time.time() - t0:.1f}s)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--term", type=int, choices=(1, 2), default=1)
    args = ap.parse_args()

    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.exit("Set DATABASE_URL, for example postgresql://localhost:5432/schoolsync")

    folder = HERE if args.term == 1 else HERE / "term_2"
    files = sorted(folder.glob("*.sql.gz"))
    if not files:
        sys.exit(f"No seed files in {folder}")

    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(DDL)
        print(f"Loading term {args.term} seed data")
        for f in files:
            load_file(conn, f)
        conn.execute("ANALYZE raw_records")
        for tenant, dataset, n in conn.execute(
            "SELECT tenant_id, dataset, count(*) FROM raw_records GROUP BY 1, 2 ORDER BY 1, 2"
        ):
            print(f"  {tenant:<14} {dataset:<12} {n:>9,} rows")
    print("Done. API keys are in seed/tenants.json.")


if __name__ == "__main__":
    main()
