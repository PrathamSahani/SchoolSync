"""Shared helpers for the SchoolSync API tests.

Environment:
  BASE_URL      where your service runs (default http://localhost:8000)
  DATABASE_URL  the database your service reads raw_records from. Some tests add small datasets of
                their own to raw_records (names start with zz_), and check whether term 2 is loaded.
"""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path

import httpx
import psycopg
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[2]
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
KEYS = {tenant: key for key, tenant in json.loads((ROOT / "seed" / "tenants.json").read_text()).items()}
GV, SR = "green_valley", "sunrise"
PROBLEM = "application/problem+json"


class Api:
    """A client for one school group: paths are relative to /v1/tenants/{tenant}."""

    def __init__(self, tenant: str, key: str | None = None):
        self.tenant = tenant
        headers = {"X-Api-Key": key if key is not None else KEYS[tenant]}
        self.http = httpx.Client(base_url=f"{BASE_URL}/v1/tenants/{tenant}", headers=headers, timeout=180)

    def get(self, path, **kw):
        return self.http.get(path, **kw)

    def post(self, path, json=None, **kw):
        return self.http.post(path, json=json, **kw)

    # -- suggestions ---------------------------------------------------------
    def suggest(self, dataset: str, columns: list[dict], expect: int = 201) -> dict:
        r = self.post("/suggestions", {"tenant_id": self.tenant, "dataset": dataset, "columns": columns})
        assert r.status_code == expect, (r.status_code, r.text[:500])
        return r.json()

    def approve(self, sid: str, columns: list[dict] | None = None, expect: int = 200):
        body = {"approved_by": "tests"}
        if columns is not None:
            body["columns"] = columns
        r = self.post(f"/suggestions/{sid}/approve", body)
        assert r.status_code == expect, (r.status_code, r.text[:500])
        return r.json()

    def versions(self, dataset: str) -> list[dict]:
        r = self.get(f"/datasets/{dataset}/versions")
        assert r.status_code == 200, r.text[:300]
        return r.json()["versions"]

    # -- builds --------------------------------------------------------------
    def build(self, dataset: str, version: int, timeout: float = 120) -> dict:
        r = self.post(f"/datasets/{dataset}/builds", {"version": version})
        assert r.status_code == 202, (r.status_code, r.text[:300])
        job_id = r.json()["job_id"]
        deadline = time.time() + timeout
        while time.time() < deadline:
            job = self.get(f"/jobs/{job_id}").json()
            if job["status"] in ("succeeded", "failed"):
                assert job["status"] == "succeeded", job
                return job
            time.sleep(0.25)
        raise AssertionError(f"build of {dataset} v{version} did not finish in {timeout}s")

    def all_rows(self, dataset: str, version: int | None = None, limit: int = 1000, kind: str = "rows") -> list:
        out, cursor = [], None
        key = "rows" if kind == "rows" else "items"
        while True:
            params = {"limit": limit}
            if version is not None:
                params["version"] = version
            if cursor:
                params["cursor"] = cursor
            r = self.get(f"/datasets/{dataset}/{kind}", params=params)
            assert r.status_code == 200, (r.status_code, r.text[:300])
            body = r.json()
            out.extend(body[key])
            cursor = body["next_cursor"]
            if not cursor:
                return out

    def join(self, left: tuple, right: tuple) -> httpx.Response:
        def side(s):
            d = {"dataset": s[0], "column": s[1]}
            if len(s) > 2:
                d["version"] = s[2]
            return d
        return self.post("/joins/check", {"left": side(left), "right": side(right)})


# -- building suggestions --------------------------------------------------------

def col(source: str, meaning: str, typ: str = "text", empty: bool = False, pid: bool = False, **extra) -> dict:
    return {"source_name": source, "meaning": meaning, "type": typ, "can_be_empty": empty, "part_of_id": pid,
            "confidence": 0.9, **extra}


def load_suggestion(term: int, tenant: str, dataset: str) -> dict:
    return json.loads((ROOT / "suggestions" / f"term_{term}" / f"{tenant}_{dataset}.json").read_text())


def check(result: dict, name: str, column: str | None = None) -> dict | None:
    for c in result["checks"]:
        if c["check"] == name and c["column"] == column:
            return c
    return None


def failing(result: dict) -> set[tuple]:
    return {(c["check"], c["column"]) for c in result["checks"] if not c["passed"]}


# -- raw data ------------------------------------------------------------------------

def db():
    assert DATABASE_URL, "Set DATABASE_URL to the database your service uses"
    return psycopg.connect(DATABASE_URL, autocommit=True)


def term2_loaded() -> bool:
    with db() as conn:
        return conn.execute("SELECT 1 FROM raw_records WHERE tenant_id = 'green_valley' AND dataset = 'exam_marks' "
                            "AND source_file = 'gv_marks_term2.xlsx' LIMIT 1").fetchone() is not None


def make_dataset(tenant: str, rows: list, prefix: str = "t") -> str:
    """Insert raw rows for a new dataset and return its name.

    rows: list of dicts (source_file 'test.csv', rows numbered from 1) or (source_file, source_row, dict).
    """
    name = f"zz_{prefix}_{uuid.uuid4().hex[:10]}"
    add_rows(tenant, name, rows)
    return name


def add_rows(tenant: str, name: str, rows: list) -> None:
    """Insert more raw rows into a dataset, as if a new file arrived."""
    data = []
    for i, r in enumerate(rows, 1):
        f, n, d = r if isinstance(r, tuple) else ("test.csv", i, r)
        data.append((tenant, name, f, n, Jsonb(d)))
    with db() as conn, conn.cursor() as cur:
        cur.executemany("INSERT INTO raw_records (tenant_id, dataset, source_file, source_row, row_data) "
                        "VALUES (%s, %s, %s, %s, %s)", data)
