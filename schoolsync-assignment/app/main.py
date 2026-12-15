from __future__ import annotations

import base64
import json
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

import psycopg
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from psycopg.types.json import Jsonb

from app.db import database_url
from app.migrate import migrate
from app.rules import (
    MEANINGS, TYPES, DATE_FORMATS, check_suggestion, convert,
    is_empty, trimmed, parse_decimal, parse_integer,
)


app = FastAPI()
executor = ThreadPoolExecutor(max_workers=4)
TENANT_KEYS = {}
TENANT_KEYS_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "seed", "tenants.json")
if os.path.exists(TENANT_KEYS_PATH):
    with open(TENANT_KEYS_PATH, "r", encoding="utf-8") as f:
        TENANT_KEYS = json.load(f)


def problem(status: int, code: str, title: str, detail: str, result=None):
    body = {"type": f"urn:schoolsync:error:{code}", "title": title, "status": status, "detail": detail}
    if result is not None:
        body["result"] = result
    return JSONResponse(status_code=status, media_type="application/problem+json", content=body)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    return problem(422, "invalid_suggestion", "Invalid request", "The request body or parameters do not match the API contract.")


@app.exception_handler(HTTPException)
async def http_handler(request: Request, exc: HTTPException):
    return problem(exc.status_code, exc.detail if isinstance(exc.detail, str) else "http_error",
                   exc.detail if isinstance(exc.detail, str) else "Request failed",
                   exc.detail if isinstance(exc.detail, str) else "The request could not be completed.")


def auth(tenant: str, x_api_key: str | None):
    if not x_api_key or TENANT_KEYS.get(x_api_key) is None:
        return None
    if TENANT_KEYS[x_api_key] != tenant:
        return None
    return tenant


def require_tenant(tenant: str, x_api_key: str | None):
    actual = auth(tenant, x_api_key)
    if actual is None:
        if not x_api_key or TENANT_KEYS.get(x_api_key) is None:
            raise HTTPException(401, "Missing or unknown API key")
        raise HTTPException(404, "Resource not found")
    return actual


def conn():
    return psycopg.connect(database_url())


def dataset_exists(tenant: str, dataset: str) -> bool:
    with conn() as c:
        row = c.execute(
            "SELECT 1 FROM raw_records WHERE tenant_id=%s AND dataset=%s LIMIT 1",
            (tenant, dataset),
        ).fetchone()
    return row is not None


def raw_rows(tenant: str, dataset: str) -> list[dict]:
    with conn() as c:
        rows = c.execute(
            "SELECT source_file, source_row, row_data FROM raw_records "
            "WHERE tenant_id=%s AND dataset=%s ORDER BY source_file, source_row",
            (tenant, dataset),
        ).fetchall()
    return [{"source_file": r[0], "source_row": r[1], "row_data": r[2]} for r in rows]


def validate_suggestion(body: dict, tenant: str, dataset: str):
    if body.get("dataset") != dataset:
        raise HTTPException(422, "Dataset must match the path")
    if "tenant_id" in body and body["tenant_id"] != tenant:
        raise HTTPException(422, "tenant_id differs from the path tenant")
    cols = body.get("columns")
    if not isinstance(cols, list) or not cols:
        raise HTTPException(422, "columns must be a non-empty array")
    source_names, meanings = set(), set()
    out = []
    for col in cols:
        if not isinstance(col, dict):
            raise HTTPException(422, "Invalid column")
        name = col.get("source_name")
        meaning = col.get("meaning")
        typ = col.get("type")
        if not isinstance(name, str) or not re.fullmatch(r"[\s\S]{1,200}", name):
            raise HTTPException(422, "Invalid source_name")
        if name in source_names:
            raise HTTPException(422, "Duplicate source_name")
        if meaning not in MEANINGS or typ not in TYPES:
            raise HTTPException(422, "Unknown meaning or type")
        if meaning in meanings:
            raise HTTPException(422, "Duplicate meaning")
        if not isinstance(col.get("can_be_empty"), bool):
            raise HTTPException(422, "can_be_empty must be boolean")
        if not isinstance(col.get("part_of_id"), bool):
            raise HTTPException(422, "part_of_id must be boolean")
        if typ == "date" and col.get("format") not in DATE_FORMATS:
            raise HTTPException(422, "Date columns require a valid format")
        if "empty_values" in col and not isinstance(col["empty_values"], list):
            raise HTTPException(422, "empty_values must be an array")
        if "confidence" in col and (not isinstance(col["confidence"], (int, float)) or isinstance(col["confidence"], bool)):
            raise HTTPException(422, "confidence must be a number")
        source_names.add(name)
        meanings.add(meaning)
        normalized = {
            "source_name": name, "meaning": meaning, "type": typ,
            "can_be_empty": col["can_be_empty"], "part_of_id": col["part_of_id"],
            "empty_values": col.get("empty_values", []),
        }
        if typ == "date":
            normalized["format"] = col["format"]
        if "confidence" in col:
            normalized["confidence"] = col["confidence"]
        out.append(normalized)
    return out


def design_key(columns: list[dict]):
    return [
        {
            "source_name": c["source_name"], "meaning": c["meaning"], "type": c["type"],
            "format": c.get("format"), "can_be_empty": c["can_be_empty"],
            "part_of_id": c["part_of_id"],
            "empty_values": c.get("empty_values", []),
        }
        for c in columns
    ]


def latest_version(tenant: str, dataset: str):
    with conn() as c:
        r = c.execute(
            "SELECT version, change_type, columns_json, created_at FROM dataset_versions "
            "WHERE tenant_id=%s AND dataset=%s ORDER BY version DESC LIMIT 1",
            (tenant, dataset),
        ).fetchone()
    return r


def change_type(old_columns, new_columns):
    if old_columns is None:
        return "first_version"
    old_by_name = {c["source_name"]: c for c in old_columns}
    new_by_name = {c["source_name"]: c for c in new_columns}
    old_names, new_names = set(old_by_name), set(new_by_name)
    added, removed = new_names - old_names, old_names - new_names
    if not added and not removed:
        if all(old_by_name[n] == new_by_name[n] for n in old_names):
            return None
        common = [n for n in old_names if n in new_names]
        changes = [(n, old_by_name[n], new_by_name[n]) for n in common
                   if any(old_by_name[n].get(k) != new_by_name[n].get(k)
                          for k in ("source_name", "meaning", "type", "format",
                                    "can_be_empty", "part_of_id", "empty_values"))]
        # Compare only design fields that define a version change.
        widened = True
        for _, old, new in changes:
            fields = ("source_name", "meaning", "format", "can_be_empty", "part_of_id", "empty_values")
            if any(old.get(k) != new.get(k) for k in fields):
                widened = False
            if not (old["type"] == "integer" and new["type"] == "decimal"):
                widened = False
        if changes and widened:
            return "type_widened"
        return "other"
    if added and not removed:
        return "column_added"
    if removed and not added:
        return "column_removed"
    if len(added) == 1 and len(removed) == 1:
        old = old_by_name[next(iter(removed))]
        new = new_by_name[next(iter(added))]
        if old["meaning"] == new["meaning"] and old["type"] == new["type"]:
            return "column_renamed"
    return "other"


def change_needs_person(old_columns, new_columns, ct):
    if ct in {"other"}:
        return True
    if ct == "column_removed" and old_columns:
        old_by_name = {c["source_name"]: c for c in old_columns}
        new_names = {c["source_name"] for c in new_columns}
        if any(not old_by_name[n]["can_be_empty"] for n in old_by_name.keys() - new_names):
            return True
    old_ids = {c["source_name"] for c in (old_columns or []) if c["part_of_id"]}
    new_ids = {c["source_name"] for c in new_columns if c["part_of_id"]}
    return bool(old_columns and old_ids != new_ids)


def save_version(tenant: str, dataset: str, columns: list[dict], ct: str):
    latest = latest_version(tenant, dataset)
    if latest:
        old_columns = latest[2]
        old_key = design_key(old_columns)
        new_key = design_key(columns)
        if old_key == new_key:
            return latest[0], False
    version = (latest[0] + 1 if latest else 1)
    with conn() as c, c.transaction():
        c.execute(
            "INSERT INTO dataset_versions (tenant_id,dataset,version,change_type,columns_json) "
            "VALUES (%s,%s,%s,%s,%s)",
            (tenant, dataset, version, ct, Jsonb(columns)),
        )
    return version, True


@app.post("/v1/tenants/{tenant}/suggestions")
async def post_suggestion(tenant: str, response: Response,
                          x_api_key: str | None = Header(default=None), body: dict = None):
    response.status_code = 201
    require_tenant(tenant, x_api_key)
    dataset = body.get("dataset") if isinstance(body, dict) else None
    if not isinstance(dataset, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", dataset):
        raise HTTPException(422, "Invalid dataset")
    if not dataset_exists(tenant, dataset):
        raise HTTPException(404, "Dataset not found")
    columns = validate_suggestion(body, tenant, dataset)
    rows = raw_rows(tenant, dataset)
    checks = check_suggestion(rows, columns)
    latest = latest_version(tenant, dataset)
    old_columns = latest[2] if latest else None
    ct = change_type(old_columns, columns)
    if ct is None:
        ct = None

    missing_column = any(not c["passed"] and c["check"] == "column_exists" for c in checks)
    failed = [c for c in checks if not c["passed"]]
    if missing_column:
        decision = "rejected"
    elif failed or change_needs_person(old_columns, columns, ct):
        decision = "needs_review"
    else:
        decision = "approved"

    suggestion_id = str(uuid.uuid4())
    version = None
    if decision == "approved":
        version, _ = save_version(tenant, dataset, columns, ct or "first_version")
        ct_result = ct
    else:
        ct_result = ct
    with conn() as c:
        c.execute(
            "INSERT INTO suggestions (id,tenant_id,dataset,suggestion_json,decision,version,change_type,checks_json) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
            (suggestion_id, tenant, dataset, Jsonb(body), decision, version, ct_result, Jsonb(checks)),
        )
    return {"suggestion_id": suggestion_id, "dataset": dataset, "decision": decision,
            "version": version, "change_type": ct_result, "checks": checks}


@app.get("/v1/tenants/{tenant}/suggestions/{suggestion_id}")
async def get_suggestion(tenant: str, suggestion_id: str, x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    with conn() as c:
        r = c.execute(
            "SELECT tenant_id,dataset,decision,version,change_type,checks_json FROM suggestions "
            "WHERE id=%s",
            (suggestion_id,),
        ).fetchone()
    if not r or r[0] != tenant:
        raise HTTPException(404, "Suggestion not found")
    return {"suggestion_id": suggestion_id, "dataset": r[1], "decision": r[2],
            "version": r[3], "change_type": r[4], "checks": r[5]}


@app.post("/v1/tenants/{tenant}/suggestions/{suggestion_id}/approve")
async def approve_suggestion(tenant: str, suggestion_id: str,
                             x_api_key: str | None = Header(default=None), body: dict = None):
    require_tenant(tenant, x_api_key)
    with conn() as c:
        r = c.execute(
            "SELECT tenant_id,dataset,suggestion_json,decision,change_type,checks_json "
            "FROM suggestions WHERE id=%s",
            (suggestion_id,),
        ).fetchone()
    if not r or r[0] != tenant:
        raise HTTPException(404, "Suggestion not found")
    if r[3] == "approved":
        raise HTTPException(409, "Suggestion is already approved")

    original = r[2]
    columns = validate_suggestion(original, tenant, r[1])
    overrides = body.get("columns", []) if isinstance(body, dict) else []
    override_by_name = {}
    if not isinstance(overrides, list):
        raise HTTPException(422, "columns must be an array")
    for override in overrides:
        if not isinstance(override, dict) or not isinstance(override.get("source_name"), str):
            raise HTTPException(422, "Invalid column override")
        override_by_name[override["source_name"]] = override
    for col in columns:
        override = override_by_name.get(col["source_name"], {})
        allowed = {"meaning", "type", "format", "can_be_empty", "part_of_id", "empty_values"}
        for key in allowed:
            if key in override:
                col[key] = override[key]
        if col["type"] == "date" and col.get("format") not in DATE_FORMATS:
            raise HTTPException(422, "Date columns require a valid format")
        if col["meaning"] not in MEANINGS or col["type"] not in TYPES:
            raise HTTPException(422, "Unknown meaning or type")

    rows = raw_rows(tenant, r[1])
    checks = check_suggestion(rows, columns)
    data_fail = [c for c in checks if not c["passed"] and c["check"] in
                 {"column_exists", "type_cast", "not_empty", "id_unique", "id_not_empty", "id_present"}]
    latest = latest_version(tenant, r[1])
    old_columns = latest[2] if latest else None
    ct = change_type(old_columns, columns)
    if ct is None:
        ct = None
    if data_fail:
        result = {"suggestion_id": suggestion_id, "dataset": r[1], "decision": "needs_review",
                  "version": None, "change_type": ct, "checks": checks}
        return JSONResponse(status_code=409, media_type="application/problem+json", content={
            "type": "urn:schoolsync:error:data_checks_failed",
            "title": "Data checks failed",
            "status": 409,
            "detail": "Fix the failing data columns and approve the suggestion again.",
            "result": result,
        })
    version, _ = save_version(tenant, r[1], columns, ct)
    with conn() as c:
        c.execute(
            "UPDATE suggestions SET decision='approved',version=%s,change_type=%s,checks_json=%s "
            "WHERE id=%s",
            (version, ct, Jsonb(checks), suggestion_id),
        )
    return {"suggestion_id": suggestion_id, "dataset": r[1], "decision": "approved",
            "version": version, "change_type": ct, "checks": checks}


@app.get("/v1/tenants/{tenant}/datasets/{dataset}/versions")
async def list_versions(tenant: str, dataset: str, x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    if not dataset_exists(tenant, dataset):
        raise HTTPException(404, "Dataset not found")
    with conn() as c:
        rs = c.execute(
            "SELECT version,change_type,created_at FROM dataset_versions "
            "WHERE tenant_id=%s AND dataset=%s ORDER BY version",
            (tenant, dataset),
        ).fetchall()
    return {"dataset": dataset, "versions": [
        {"version": r[0], "change_type": r[1], "created_at": r[2].isoformat()}
        for r in rs
    ]}


@app.get("/v1/tenants/{tenant}/datasets/{dataset}/versions/{version}")
async def get_version(tenant: str, dataset: str, version: int,
                      x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    with conn() as c:
        r = c.execute(
            "SELECT change_type,columns_json,created_at FROM dataset_versions "
            "WHERE tenant_id=%s AND dataset=%s AND version=%s",
            (tenant, dataset, version),
        ).fetchone()
    if not r:
        raise HTTPException(404, "Version not found")
    return {"dataset": dataset, "version": version, "change_type": r[0],
            "columns": r[1], "created_at": r[2].isoformat()}


def completed_build(tenant: str, dataset: str, version: int) -> bool:
    with conn() as c:
        r = c.execute(
            "SELECT 1 FROM clean_rows WHERE tenant_id=%s AND dataset=%s AND version=%s LIMIT 1",
            (tenant, dataset, version),
        ).fetchone()
    return r is not None


def default_version(tenant: str, dataset: str):
    with conn() as c:
        r = c.execute(
            "SELECT active_version FROM active_versions WHERE tenant_id=%s AND dataset=%s",
            (tenant, dataset),
        ).fetchone()
        if r and r[0] is not None:
            return r[0]
        r = c.execute(
            "SELECT DISTINCT version FROM clean_rows WHERE tenant_id=%s AND dataset=%s "
            "ORDER BY version DESC LIMIT 1",
            (tenant, dataset),
        ).fetchone()
    return r[0] if r else None


def build_clean_table(job_id: str, tenant: str, dataset: str, version: int, columns: list[dict]):
    build_id = job_id
    try:
        with conn() as c, c.transaction():
            c.execute(
                "UPDATE build_jobs SET status='running' WHERE job_id=%s",
                (job_id,),
            )
        rows = raw_rows(tenant, dataset)
        clean = []
        rejected = []
        id_columns = [c for c in columns if c["part_of_id"]]
        seen_ids = set()
        for r in sorted(rows, key=lambda x: (x["source_file"], x["source_row"])):
            row_rejected = False
            payload = {}
            id_key = None
            if id_columns:
                id_values = []
                id_empty = False
                for col in id_columns:
                    value = r["row_data"].get(col["source_name"])
                    if is_empty(value, col):
                        id_empty = True
                        rejected.append((r["source_file"], r["source_row"], col["source_name"],
                                         None if value is None else trimmed(value), "empty_not_allowed"))
                    else:
                        id_values.append(trimmed(value))
                id_key = tuple(id_values) if not id_empty else None

            for col in columns:
                name = col["source_name"]
                meaning = col["meaning"]
                value = r["row_data"].get(name)
                if is_empty(value, col):
                    if not col["can_be_empty"]:
                        rejected.append((r["source_file"], r["source_row"], name,
                                         None if value is None else trimmed(value), "empty_not_allowed"))
                        row_rejected = True
                    payload[meaning] = None
                    continue
                try:
                    payload[meaning] = convert(value, col)
                except (ValueError, TypeError):
                    rejected.append((r["source_file"], r["source_row"], name, trimmed(value), "cannot_convert"))
                    row_rejected = True
                    payload[meaning] = None

            if id_key is not None:
                if id_key in seen_ids:
                    rejected.append((r["source_file"], r["source_row"], None, None, "duplicate_id"))
                    row_rejected = True
                else:
                    seen_ids.add(id_key)

            if not row_rejected:
                clean.append((tenant, dataset, build_id, r["source_file"], r["source_row"], payload))

        received = len(rows)
        loaded = len(clean)
        rejected_count = received - loaded

        with conn() as c, c.transaction():
            c.execute("DELETE FROM clean_rows_staging WHERE build_id=%s", (build_id,))
            c.execute("DELETE FROM rejected_rows_staging WHERE build_id=%s", (build_id,))
            if clean:
                with c.cursor().copy(
                    "COPY clean_rows_staging (tenant_id,dataset,build_id,source_file,source_row,payload) FROM STDIN"
                ) as cp:
                    for item in clean:
                        cp.write_row((*item[:5], Jsonb(item[5])))
            if rejected:
                with c.cursor().copy(
                    "COPY rejected_rows_staging (tenant_id,dataset,build_id,source_file,source_row,column_name,value,reason) FROM STDIN"
                ) as cp:
                    for item in rejected:
                        cp.write_row((tenant, dataset, build_id, *item))

            c.execute(
                "DELETE FROM clean_rows WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (tenant, dataset, version),
            )
            c.execute(
                "INSERT INTO clean_rows (tenant_id,dataset,version,source_file,source_row,payload) "
                "SELECT tenant_id,dataset,%s,source_file,source_row,payload "
                "FROM clean_rows_staging WHERE build_id=%s",
                (version, build_id),
            )
            c.execute(
                "DELETE FROM rejected_rows WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (tenant, dataset, version),
            )
            c.execute(
                "INSERT INTO rejected_rows (tenant_id,dataset,version,source_file,source_row,column_name,value,reason) "
                "SELECT tenant_id,dataset,%s,source_file,source_row,column_name,value,reason "
                "FROM rejected_rows_staging WHERE build_id=%s",
                (version, build_id),
            )
            c.execute("DELETE FROM clean_rows_staging WHERE build_id=%s", (build_id,))
            c.execute("DELETE FROM rejected_rows_staging WHERE build_id=%s", (build_id,))
            c.execute(
                "UPDATE build_jobs SET status='succeeded',rows_received=%s,rows_loaded=%s,rows_rejected=%s,error=NULL "
                "WHERE job_id=%s",
                (received, loaded, rejected_count, job_id),
            )
    except Exception as exc:
        try:
            with conn() as c, c.transaction():
                c.execute(
                    "UPDATE build_jobs SET status='failed',error=%s WHERE job_id=%s",
                    (str(exc), job_id),
                )
        except Exception:
            pass


@app.post("/v1/tenants/{tenant}/datasets/{dataset}/builds")
async def start_build(tenant: str, dataset: str,
                      x_api_key: str | None = Header(default=None), body: dict = None):
    require_tenant(tenant, x_api_key)
    if not dataset_exists(tenant, dataset):
        raise HTTPException(404, "Dataset not found")
    version = body.get("version") if isinstance(body, dict) else None
    if not isinstance(version, int) or isinstance(version, bool):
        raise HTTPException(422, "version must be an integer")
    with conn() as c:
        r = c.execute(
            "SELECT columns_json FROM dataset_versions "
            "WHERE tenant_id=%s AND dataset=%s AND version=%s",
            (tenant, dataset, version),
        ).fetchone()
    if not r:
        raise HTTPException(404, "Version not found")
    job_id = str(uuid.uuid4())
    with conn() as c, c.transaction():
        c.execute(
            "INSERT INTO build_jobs (job_id,tenant_id,dataset,version,status) "
            "VALUES (%s,%s,%s,%s,'queued')",
            (job_id, tenant, dataset, version),
        )
    executor.submit(build_clean_table, job_id, tenant, dataset, version, r[0])
    return JSONResponse(status_code=202, content={"job_id": job_id})


@app.get("/v1/tenants/{tenant}/jobs/{job_id}")
async def get_job(tenant: str, job_id: str, x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    with conn() as c:
        r = c.execute(
            "SELECT tenant_id,dataset,version,status,rows_received,rows_loaded,rows_rejected,error "
            "FROM build_jobs WHERE job_id=%s",
            (job_id,),
        ).fetchone()
    if not r or r[0] != tenant:
        raise HTTPException(404, "Job not found")
    return {"job_id": job_id, "dataset": r[1], "version": r[2], "status": r[3],
            "rows_received": r[4], "rows_loaded": r[5], "rows_rejected": r[6],
            "error": r[7]}


@app.on_event("startup")
async def startup():
    migrate()


def make_cursor(source_file: str, source_row: int) -> str:
    raw = json.dumps([source_file, source_row], ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def parse_cursor(cursor: str):
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        value = json.loads(raw)
        return value[0], int(value[1])
    except Exception:
        raise HTTPException(422, "Invalid cursor")


@app.get("/v1/tenants/{tenant}/datasets/{dataset}/rows")
async def get_rows(tenant: str, dataset: str, version: int | None = None,
                   limit: int = 100, cursor: str | None = None,
                   x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    if not dataset_exists(tenant, dataset):
        raise HTTPException(404, "Dataset not found")
    if limit < 1 or limit > 1000:
        raise HTTPException(422, "limit must be between 1 and 1000")
    if version is None:
        version = default_version(tenant, dataset)
    if version is None:
        return problem(409, "not_built", "No completed build", "Dataset has no completed build.")
    with conn() as c:
        exists = c.execute(
            "SELECT 1 FROM clean_rows WHERE tenant_id=%s AND dataset=%s AND version=%s LIMIT 1",
            (tenant, dataset, version),
        ).fetchone()
    if not exists:
        return problem(409, "not_built", "Version not built",
                       "The requested version has no completed build.")
    after_file, after_row = (None, None)
    if cursor:
        after_file, after_row = parse_cursor(cursor)
    with conn() as c:
        if after_file is None:
            rs = c.execute(
                "SELECT source_file,source_row,payload FROM clean_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s "
                "ORDER BY source_file,source_row LIMIT %s",
                (tenant, dataset, version, limit + 1),
            ).fetchall()
        else:
            rs = c.execute(
                "SELECT source_file,source_row,payload FROM clean_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s "
                "AND (source_file,source_row) > (%s,%s) "
                "ORDER BY source_file,source_row LIMIT %s",
                (tenant, dataset, version, after_file, after_row, limit + 1),
            ).fetchall()
    has_more = len(rs) > limit
    rs = rs[:limit]
    rows = []
    for source_file, source_row, payload in rs:
        row = {"source_file": source_file, "source_row": source_row}
        row.update(payload)
        rows.append(row)
    next_cursor = make_cursor(rs[-1][0], rs[-1][1]) if has_more and rs else None
    return {"dataset": dataset, "version": version, "rows": rows, "next_cursor": next_cursor}


@app.get("/v1/tenants/{tenant}/datasets/{dataset}/rejected")
async def get_rejected(tenant: str, dataset: str, version: int,
                       limit: int = 100, cursor: str | None = None,
                       x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    if not dataset_exists(tenant, dataset):
        raise HTTPException(404, "Dataset not found")
    if limit < 1 or limit > 1000:
        raise HTTPException(422, "limit must be between 1 and 1000")
    with conn() as c:
        built = c.execute(
            "SELECT 1 FROM clean_rows WHERE tenant_id=%s AND dataset=%s AND version=%s LIMIT 1",
            (tenant, dataset, version),
        ).fetchone()
        # A build with every row rejected has no clean_rows, so use job success as proof.
        if not built:
            built = c.execute(
                "SELECT 1 FROM build_jobs WHERE tenant_id=%s AND dataset=%s AND version=%s "
                "AND status='succeeded' LIMIT 1",
                (tenant, dataset, version),
            ).fetchone()
    if not built:
        raise HTTPException(409, "The requested version is not built")
    after_file, after_row, after_col = None, None, None
    if cursor:
        after_file, after_row = parse_cursor(cursor)
    with conn() as c:
        if after_file is None:
            rs = c.execute(
                "SELECT source_file,source_row,column_name,value,reason FROM rejected_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s "
                "ORDER BY source_file,source_row,column_name LIMIT %s",
                (tenant, dataset, version, limit + 1),
            ).fetchall()
        else:
            rs = c.execute(
                "SELECT source_file,source_row,column_name,value,reason FROM rejected_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s "
                "AND (source_file,source_row,COALESCE(column_name,'')) > (%s,%s,%s) "
                "ORDER BY source_file,source_row,column_name LIMIT %s",
                (tenant, dataset, version, after_file, after_row, after_col or "", limit + 1),
            ).fetchall()
    has_more = len(rs) > limit
    rs = rs[:limit]
    items = [
        {"source_file": r[0], "source_row": r[1], "column": r[2], "value": r[3], "reason": r[4]}
        for r in rs
    ]
    next_cursor = make_cursor(rs[-1][0], rs[-1][1]) if has_more and rs else None
    return {"dataset": dataset, "version": version, "items": items, "next_cursor": next_cursor}


@app.post("/v1/tenants/{tenant}/joins/check")
async def check_join(tenant: str, x_api_key: str | None = Header(default=None), body: dict = None):
    require_tenant(tenant, x_api_key)
    if not isinstance(body, dict) or not isinstance(body.get("left"), dict) or not isinstance(body.get("right"), dict):
        raise HTTPException(422, "left and right sides are required")

    def resolve(side):
        dataset = side.get("dataset")
        meaning = side.get("column")
        if not isinstance(dataset, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", dataset):
            raise HTTPException(422, "Invalid dataset")
        if meaning not in MEANINGS:
            raise HTTPException(422, "Invalid join column")
        if not dataset_exists(tenant, dataset):
            raise HTTPException(404, "Dataset not found")
        version = side.get("version") or default_version(tenant, dataset)
        if version is None:
            raise HTTPException(409, "Join side has no completed build")
        with conn() as c:
            r = c.execute(
                "SELECT columns_json FROM dataset_versions "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (tenant, dataset, version),
            ).fetchone()
        if not r:
            raise HTTPException(404, "Version not found")
        col = next((c for c in r[0] if c["meaning"] == meaning), None)
        if not col:
            raise HTTPException(422, "Column is not in that version")
        with conn() as c:
            built = c.execute(
                "SELECT 1 FROM clean_rows WHERE tenant_id=%s AND dataset=%s AND version=%s LIMIT 1",
                (tenant, dataset, version),
            ).fetchone()
            if not built:
                built = c.execute(
                    "SELECT 1 FROM build_jobs WHERE tenant_id=%s AND dataset=%s AND version=%s "
                    "AND status='succeeded' LIMIT 1",
                    (tenant, dataset, version),
                ).fetchone()
        if not built:
            raise HTTPException(409, "Join side is not built")
        with conn() as c:
            values = c.execute(
                "SELECT payload->>%s FROM clean_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (meaning, tenant, dataset, version),
            ).fetchall()
        vals = [v[0] for v in values if v[0] is not None and v[0] != ""]
        return dataset, version, col["type"], vals, len(values)

    ld, lv, lt, left_vals, left_rows = resolve(body["left"])
    rd, rv, rt, right_vals, right_rows = resolve(body["right"])
    if lt != rt:
        raise HTTPException(422, "The two columns have different types")
    left_set = set(left_vals)
    right_set = set(right_vals)
    left_unique = len(left_vals) == len(left_set)
    right_unique = len(right_vals) == len(right_set)
    right_counts = {}
    for v in right_vals:
        right_counts[v] = right_counts.get(v, 0) + 1
    matches = sum(1 for v in left_vals if v in right_set)
    match_rate = (matches / len(left_vals)) if left_vals else 0.0
    double_counts = any(right_counts[v] > 1 for v in left_vals if v in right_counts)
    if left_unique and right_unique:
        kind = "one_to_one"
    elif left_unique and not right_unique:
        kind = "one_to_many"
    elif not left_unique and right_unique:
        kind = "many_to_one"
    else:
        kind = "many_to_many"
    decision = "safe" if not double_counts and match_rate >= 0.95 else "unsafe"
    return {"left_rows": left_rows, "right_rows": right_rows,
            "left_unique": left_unique, "right_unique": right_unique,
            "match_rate": match_rate, "kind": kind,
            "double_counts": double_counts, "decision": decision}


@app.post("/v1/tenants/{tenant}/datasets/{dataset}/versions/{version}/activate")
async def activate_version(tenant: str, dataset: str, version: int,
                           x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    if not dataset_exists(tenant, dataset):
        raise HTTPException(404, "Dataset not found")
    with conn() as c:
        r = c.execute(
            "SELECT columns_json FROM dataset_versions "
            "WHERE tenant_id=%s AND dataset=%s AND version=%s",
            (tenant, dataset, version),
        ).fetchone()
    if not r:
        raise HTTPException(404, "Version not found")
    with conn() as c:
        active = c.execute(
            "SELECT active_version,previous_version FROM active_versions "
            "WHERE tenant_id=%s AND dataset=%s",
            (tenant, dataset),
        ).fetchone()
    active_version = active[0] if active else default_version(tenant, dataset)
    if active_version == version:
        return {"dataset": dataset, "active_version": version}

    job_id = str(uuid.uuid4())
    with conn() as c, c.transaction():
        c.execute(
            "INSERT INTO build_jobs (job_id,tenant_id,dataset,version,status) "
            "VALUES (%s,%s,%s,%s,'queued')",
            (job_id, tenant, dataset, version),
        )
    build_clean_table(job_id, tenant, dataset, version, r[0])
    with conn() as c:
        job = c.execute("SELECT status FROM build_jobs WHERE job_id=%s", (job_id,)).fetchone()
    if not job or job[0] != "succeeded":
        raise HTTPException(409, "The new version could not be built")

    if active_version is not None:
        with conn() as c:
            old_rows = c.execute(
                "SELECT source_file,source_row,payload FROM clean_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (tenant, dataset, active_version),
            ).fetchall()
            new_rows = c.execute(
                "SELECT source_file,source_row,payload FROM clean_rows "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (tenant, dataset, version),
            ).fetchall()
        old_keys = {(x[0], x[1]) for x in old_rows}
        new_keys = {(x[0], x[1]) for x in new_rows}
        if old_keys - new_keys:
            raise HTTPException(409, "Activation would reject rows loaded by the active version")
        old_by_key = {(x[0], x[1]): x[2] for x in old_rows}
        new_by_key = {(x[0], x[1]): x[2] for x in new_rows}
        with conn() as c:
            old_columns = c.execute(
                "SELECT columns_json FROM dataset_versions "
                "WHERE tenant_id=%s AND dataset=%s AND version=%s",
                (tenant, dataset, active_version),
            ).fetchone()
        old_meanings = {x["meaning"]: x["type"] for x in (old_columns[0] if old_columns else [])}
        new_meanings = {x["meaning"]: x["type"] for x in r[0]}
        common_numeric = [
            meaning for meaning, typ in new_meanings.items()
            if typ in {"integer", "decimal"} and old_meanings.get(meaning) in {"integer", "decimal"}
        ]
        for meaning in common_numeric:
            old_sum = sum(float((old_by_key[k].get(meaning) or 0)) for k in old_keys & new_keys)
            new_sum = sum(float((new_by_key[k].get(meaning) or 0)) for k in old_keys & new_keys)
            if abs(old_sum - new_sum) > 1e-9:
                raise HTTPException(409, "Activation would change numeric totals")

    with conn() as c, c.transaction():
        c.execute(
            "INSERT INTO active_versions (tenant_id,dataset,active_version,previous_version) "
            "VALUES (%s,%s,%s,%s) "
            "ON CONFLICT (tenant_id,dataset) DO UPDATE "
            "SET previous_version=active_versions.active_version,active_version=EXCLUDED.active_version",
            (tenant, dataset, version, active_version),
        )
    return {"dataset": dataset, "active_version": version}


@app.post("/v1/tenants/{tenant}/datasets/{dataset}/versions/{version}/rollback")
async def rollback_version(tenant: str, dataset: str, version: int,
                           x_api_key: str | None = Header(default=None)):
    require_tenant(tenant, x_api_key)
    with conn() as c:
        r = c.execute(
            "SELECT active_version,previous_version FROM active_versions "
            "WHERE tenant_id=%s AND dataset=%s",
            (tenant, dataset),
        ).fetchone()
    if not r or r[0] != version or r[1] is None:
        raise HTTPException(409, "There is no previous active version to roll back to")
    with conn() as c, c.transaction():
        c.execute(
            "UPDATE active_versions SET active_version=%s,previous_version=%s "
            "WHERE tenant_id=%s AND dataset=%s",
            (r[1], r[0], tenant, dataset),
        )
    return {"dataset": dataset, "active_version": r[1]}
