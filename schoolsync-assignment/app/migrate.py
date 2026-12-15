from app.db import database_url
import psycopg


SCHEMA = """
CREATE TABLE IF NOT EXISTS suggestions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    suggestion_json JSONB NOT NULL,
    decision TEXT NOT NULL,
    version INTEGER,
    change_type TEXT,
    checks_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS dataset_versions (
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    version INTEGER NOT NULL,
    change_type TEXT NOT NULL,
    columns_json JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (tenant_id, dataset, version)
);
CREATE TABLE IF NOT EXISTS build_jobs (
    job_id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    version INTEGER NOT NULL,
    status TEXT NOT NULL,
    rows_received INTEGER,
    rows_loaded INTEGER,
    rows_rejected INTEGER,
    error TEXT
);
CREATE TABLE IF NOT EXISTS clean_rows (
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    version INTEGER NOT NULL,
    source_file TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (tenant_id, dataset, version, source_file, source_row)
);
CREATE INDEX IF NOT EXISTS clean_rows_page_idx
    ON clean_rows (tenant_id, dataset, version, source_file, source_row);
CREATE TABLE IF NOT EXISTS rejected_rows (
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    version INTEGER NOT NULL,
    source_file TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    column_name TEXT,
    value TEXT,
    reason TEXT NOT NULL,
    PRIMARY KEY (tenant_id, dataset, version, source_file, source_row, reason, column_name)
);
CREATE INDEX IF NOT EXISTS rejected_rows_page_idx
    ON rejected_rows (tenant_id, dataset, version, source_file, source_row, column_name);
CREATE TABLE IF NOT EXISTS active_versions (
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    active_version INTEGER,
    previous_version INTEGER,
    PRIMARY KEY (tenant_id, dataset)
);
CREATE TABLE IF NOT EXISTS clean_rows_staging (
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    build_id TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    payload JSONB NOT NULL,
    PRIMARY KEY (build_id, source_file, source_row)
);
CREATE TABLE IF NOT EXISTS rejected_rows_staging (
    tenant_id TEXT NOT NULL,
    dataset TEXT NOT NULL,
    build_id TEXT NOT NULL,
    source_file TEXT NOT NULL,
    source_row INTEGER NOT NULL,
    column_name TEXT,
    value TEXT,
    reason TEXT NOT NULL
);
"""


def migrate():
    url = database_url()
    if not url:
        raise RuntimeError("DATABASE_URL is required")
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute(SCHEMA)


if __name__ == "__main__":
    migrate()
