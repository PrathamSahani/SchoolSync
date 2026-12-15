# ADR: SchoolSync storage and build design

## Status

Accepted for the take-home implementation.

## Context

SchoolSync receives raw JSON rows for each tenant and must safely evaluate
AI-generated designs before storing a version. The system must preserve leading
zeros, reject bad casts, distinguish repeated IDs, retain rejected values, support
rebuilds, and prevent tenant data from mixing.

The assignment also requires repeated builds to be side-effect free and a
250,000-row attendance build to remain practical on a normal machine.

## Decision

Use FastAPI for HTTP handling and PostgreSQL for all durable application state.

- Store raw rows unchanged in `raw_records`; the service never edits this table.
- Keep suggestion validation functions in `app/rules.py`, separate from FastAPI and
  PostgreSQL.
- Store immutable designs in `dataset_versions`.
- Store suggestion records and their latest check results in `suggestions`.
- Store build status and counters in `build_jobs`.
- Store clean row payloads in `clean_rows`, keyed by tenant, dataset, version,
  source file, and source row.
- Store individual rejected values in `rejected_rows`.
- Stage a rebuild in `clean_rows_staging` and `rejected_rows_staging`, then replace
  the previous final rows in one transaction.
- Store active and previous versions per tenant/dataset in `active_versions`.

Every clean payload is JSONB keyed by the saved column `meaning`. Typed values are
created during conversion and stored as JSON numbers, JSON strings, JSON booleans,
or JSON null values.

Tenant identity is verified once from the API key and requested tenant path before
database queries. Source names and meanings are never used as SQL identifiers.

### Clean-table layout

The assignment has no requirement to expose physical PostgreSQL table names as
the API contract is JSON-based. Physical clean tables therefore do not use names
derived from tenant or source data.

The current layout uses one storage table, `clean_rows`, instead of one database
table per tenant/dataset/version:

```text
clean_rows
  tenant_id
  dataset
  version
  source_file
  source_row
  payload (JSONB)
  PRIMARY KEY (tenant_id, dataset, version, source_file, source_row)
```

For example, Green Valley's approved students version 2 is addressed by
`tenant_id = 'green_valley'`, `dataset = 'students'`, and `version = 2`. Its
`payload` contains the API field names for the saved meanings, such as
`student_id`, `student_name`, and `section`, with converted values.

This layout is intentionally different from version names in SQL. The API version
number remains the public identity. PostgreSQL storage keys only use trusted,
controlled values plus the immutable source row coordinates.

The matching rejected-value layout uses `rejected_rows` and is similarly keyed by
tenant, dataset, version, source file, and source row. Staging tables have
`build_id` keys instead of version keys because they belong to an unfinished
build.

### Scaling to 50 tenants and many versions

The first implementation keeps fixed physical tables and partitions the logical
data through tenant, dataset, and version keys. It can scale well for the
take-home workload because source row counts and version counts are small relative
to tenant volume and every primary access path includes them.

With 50 school groups, the database should enforce tenant isolation in every query.
The existing primary key and indexes are the first line of access isolation:

- `clean_rows` is indexed by `(tenant_id, dataset, version, source_file, source_row)`.
- `rejected_rows` uses the same tenant/dataset/version scope.
- `raw_records` is indexed by `(tenant_id, dataset, source_file, source_row)`.
- `dataset_versions` uses `(tenant_id, dataset, version)` as a primary key.

Many versions are not overwritten. Old versions remain in `clean_rows` until an
explicit retention policy removes them. The recommended production policy is:

1. Keep the active version and a small number of recent rollback versions.
2. Archive older versions outside the hot database or mark them for eviction.
3. Record a separate `active_version` pointer instead of renaming tables.
4. Use database partitions or separate schemas if row volume grows beyond a
   single-table design.

At substantially larger scale, the JSONB payload can be replaced or supplemented
with generated native SQL tables. Each physical table should still be generated
from an approved immutable version and addressed by an internal generated key, for
example `clean_<dataset_hash>_<version>` or a schema-qualified table name. Tenant
and source data must never be interpolated directly into identifiers. Reports can
use a stable view or API resolver that maps the active version to its complete
physical table.

## Alternatives considered

### Generated typed SQL tables

Creating one physical table per tenant, dataset, and version would provide stronger
native SQL types but require dynamic table and column identifiers. The assignment
explicitly treats client column names as unsafe, so the extra schema-management and
SQL-identifier work was not selected for the first implementation.

### Processing every raw row one at a time

Python row iteration is used for conversion and validation, but the final build data
is staged and written through PostgreSQL `COPY` operations. This avoids individual
`INSERT` calls for the largest seed tables.

### External queue or cache

PostgreSQL is sufficient for this assignment and is already required. Durable build
jobs and staging tables avoid introducing Redis or a message broker.

## Consequences

This design keeps versioned tables side by side and makes rebuilds repeatable. It
does not create duplicate clean rows and leaves raw rows untouched.

The main tradeoff is that JSONB payload access is less efficient and less strongly
typed than native SQL columns. A production implementation could generate native
typed tables or use partitioned warehouse storage behind the same version API.

At larger scale, `build_jobs` could be consumed by dedicated workers and build
execution could move outside the API process. The staging and swap protocol should
remain transaction-based so readers never observe a partial build.

Tenant, dataset, version, source file, and source row indexes support the primary
pagination and rebuild access paths.
