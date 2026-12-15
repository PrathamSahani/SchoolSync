# SchoolSync

SchoolSync is a FastAPI and PostgreSQL service that validates AI-generated table
designs, saves approved immutable versions, and builds typed clean tables from raw
JSON rows.

The repository implements the `/v1/tenants/{tenant}` API described in
[`openapi.yaml`](openapi.yaml), including suggestions, approvals, versions, builds,
pagination, joins, tenant isolation, and the bonus activation/rollback endpoints.

## Requirements

- Windows with PostgreSQL 16 running locally
- Python 3.11 or newer
- A PostgreSQL role named `schoolsync`
- Two PostgreSQL databases: `schoolsync` and `schoolsync_test`
- GNU Make available on `PATH`

## 1. Create PostgreSQL resources

The following commands use the local PostgreSQL administrator account. Adjust the
role password or database names only if they are also changed in the environment
configuration.

Run this in PostgreSQL as an administrator:

```sql
CREATE ROLE schoolsync LOGIN PASSWORD 'schoolsync';
CREATE DATABASE schoolsync OWNER schoolsync;
CREATE DATABASE schoolsync_test OWNER schoolsync;
```

The role and database creation commands are only for local setup. Do not commit
real credentials or an environment file.

## 2. Configure the environment

From PowerShell in the repository root:

```powershell
Copy-Item .env.example .env
$env:DATABASE_URL='postgresql://schoolsync:schoolsync@localhost:5432/schoolsync'
$env:TEST_DATABASE_URL='postgresql://schoolsync:schoolsync@localhost:5432/schoolsync_test'
$env:BASE_URL='http://localhost:8000'
```

Environment variables are intentionally used instead of secrets in source control:

- `DATABASE_URL`: database used by the API and seed loader
- `TEST_DATABASE_URL`: database available to database tests
- `BASE_URL`: address used by the public HTTP tests

## 3. Set up and run

```powershell
make setup
make migrate
make seed
make run
```

`make setup` creates `.venv` and installs dependencies.

`make migrate` creates the service tables. It is safe to run against an empty
database and does not change `raw_records`.

`make seed` loads Term 1 raw data. It replaces source files already loaded under
the same tenant, dataset, and source file instead of duplicating them.

`make run` starts the service at `http://localhost:8000`. Keep this terminal
running while executing HTTP tests.

## 4. Run tests

Open a second PowerShell terminal and set the environment variables:

```powershell
$env:DATABASE_URL='postgresql://schoolsync:schoolsync@localhost:5432/schoolsync'
$env:TEST_DATABASE_URL='postgresql://schoolsync:schoolsync@localhost:5432/schoolsync_test'
$env:BASE_URL='http://localhost:8000'

make test
```

The test command runs the pytest suite in `tests/` against the API started with
`make run`.

To rerun from a clean state, recreate or truncate the service database before
running `make migrate` and `make seed` again.

## 5. Load and test Term 2

Term 2 adds new exam-mark rows and a new student column. Load it while the API is
running or stopped:

```powershell
$env:DATABASE_URL='postgresql://schoolsync:schoolsync@localhost:5432/schoolsync'
.venv/Scripts/python.exe seed/load_seed.py --term 2

$env:BASE_URL='http://localhost:8000'
make test
```

The public test configuration skips Term 1-only checks after it detects Term 2
data and enables the Term 2 checks.

## API authentication

API keys are mapped to tenants in [`seed/tenants.json`](seed/tenants.json). A key
used for the wrong tenant returns `404`.

Example:

```powershell
curl.exe -X POST "http://localhost:8000/v1/tenants/green_valley/suggestions" `
  -H "X-Api-Key: gv_live_7f3a9c51e2" `
  -H "Content-Type: application/json" `
  --data-binary "@suggestions/term_1/green_valley_exam_marks.json"
```

## Make targets

| Target | Purpose |
|---|---|
| `make setup` | Create `.venv` and install dependencies |
| `make migrate` | Create or update the service tables |
| `make seed` | Load Term 1 raw records |
| `make run` | Start the FastAPI service on port 8000 |
| `make test` | Run the pytest suite |

## Implementation outline

- [`app/main.py`](app/main.py): FastAPI routes, tenant/key enforcement, pagination,
  jobs, join checks, and activation/rollback endpoints
- [`app/rules.py`](app/rules.py): Pure casting and suggestion-check rules
- [`app/migrate.py`](app/migrate.py): PostgreSQL service schema
- [`app/db.py`](app/db.py): Database URL and connection handling
- [`tests/test_rules.py`](tests/test_rules.py): Unit tests for conversion behavior
- [`tests/public/`](tests/public): Public HTTP test suite

All client-supplied names and values are kept out of SQL identifiers. SQL uses
parameterized values, and JSON payload fields are named by the saved
`meaning` rather than by source column names.

## Builds

Building a version stages new clean and rejected rows, then replaces the previous
rows for that tenant, dataset, and version in a PostgreSQL transaction. Repeated
builds replace the same version instead of duplicating rows.

Readers receive the active version when one has been activated. Otherwise, they
receive the highest version with a completed build.

## Submission and pull request

1. Initialize or open the repository in Git.
2. Commit the starter repository as `main` as the baseline.
3. Create a feature branch such as `feature/schoolsync`.
4. Add all implementation, tests, and documentation.
5. Push the branch and open a pull request into `main`.
6. Include setup steps, test results, assumptions, and any known remaining work.

Do not include `.env`, `.venv`, PostgreSQL data directories, local databases,
credentials, or temporary test output.
