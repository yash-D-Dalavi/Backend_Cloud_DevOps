# IMDX Track 1 - Resumable multi-tenant file transfer (Backend, Cloud & DevOps)

An HTTP service where a client uploads a large file in chunks, resumes after any failure, verifies integrity,
and downloads it with HTTP Range - with per-tenant quotas, signed expiring links, abandoned-transfer cleanup
and crash safety (`kill -9`).

**Stack:** Python 3.12, FastAPI, Uvicorn, SQLAlchemy 2.0, psycopg 3, Pydantic v2, PostgreSQL 16, pytest, ruff.
Files live on a Docker volume behind a small storage interface (`app/storage/`) so S3/MinIO can be plugged in.

> **Only the backend is scored.** `/ui` is an optional single-file test console (plain HTML/JS, no build step)
> for poking at uploads, pause/resume, Range downloads, signed links and quotas by hand. Nothing depends on it.

Read **`decisions.md`** for the design answers (Q1-Q5), the AI log, the requirements table and the stand-ins table
(it says honestly what was and was not run).

---

## 1. Quick start (clean clone, Docker)

Prerequisites: Docker with the Compose plugin, `make`, and Python 3 (only for `make test/lint/load`).

```bash
git clone <your-repo-url> imdx-track1 && cd imdx-track1
make up                  # builds the image, starts Postgres 16 + the app (mem_limit 256m), waits until healthy
curl http://localhost:8000/healthz
# API docs: http://localhost:8000/docs      Test console: http://localhost:8000/ui
```

No `.env` is needed: every variable has a dev default in `docker-compose.yml`. To customise: `cp .env.example .env`.

| Command | What it does |
|---|---|
| `make up` / `make down` | start / stop (`down` also deletes the volumes) |
| `make run` | run the app on the host (starts only the db container) |
| `make test` | pytest (123 tests) against the compose Postgres |
| `make lint` | `ruff check .` |
| `make load` | **1 GiB** upload, parallel chunks, `kill -9` the app container mid-upload, resume, `kill -9` again **during complete**, resume, verify SHA-256 and Range - against the real 256 MB container (fresh volumes each run) |
| `make load-local` | the same script with a local uvicorn process instead of the container |
| `make zip` | build `imdx-track1-backend-submission.zip` |

No Docker? Use your own Postgres 16: run `make env`, edit `DATABASE_URL` and `TEST_DATABASE_URL` in `.env`, then
`SKIP_DB=1 make run` / `SKIP_DB=1 make test` (the test database is created if missing; the role needs CREATEDB).

## 2. Seeded tenants and API keys (development only, NOT secret)

Two tenants are inserted idempotently at every startup (`app/seed.py`). Quotas are stored in the DB and never
overwritten by a restart.

| Tenant id | Name | API key (`X-API-Key`) | Quota |
|---|---|---|---|
| `tenant-a` | Tenant A | `dev-key-tenant-a` | 2147483648 (2 GiB) |
| `tenant-b` | Tenant B | `dev-key-tenant-b` | 5368709120 (5 GiB) |

Keys are overridable via `TENANT_A_KEY` / `TENANT_B_KEY`. Only their SHA-256 is stored in the database.
`LINK_SIGNING_SECRET` has no built-in default (min 16 chars); compose and `.env.example` supply a dev value.

Unauthenticated on purpose: `GET /d/{token}` (the signed token is the credential), `GET /healthz` (liveness probe,
returns `{"status":"ok"}`), and `GET /ui` (a static page that contains no data). Everything else needs `X-API-Key`.

## 3. API tour with curl

```bash
K=dev-key-tenant-a; H="X-API-Key: $K"; B=http://localhost:8000
head -c 5000000 /dev/urandom > /tmp/demo.bin                       # ~4.8 MiB test file
SHA=$(sha256sum /tmp/demo.bin | cut -d' ' -f1)

# 1. start (chunk_size 1 MiB..16 MiB). 201 + transfer_id, total_chunks
TID=$(curl -s -H "$H" -H 'Content-Type: application/json' -X POST $B/transfers \
  -d "{\"tenant\":\"tenant-a\",\"filename\":\"demo.bin\",\"size_bytes\":5000000,\"sha256\":\"$SHA\",\"chunk_size\":1048576}" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["transfer_id"])'); echo $TID

# 2. upload chunks (any order, up to 8 in parallel). Chunk n = bytes [n*1048576, (n+1)*1048576)
mkdir -p /tmp/chunks && split -b 1048576 -d -a 3 /tmp/demo.bin /tmp/chunks/c_
for f in /tmp/chunks/c_*; do n=$((10#${f##*_}))
  curl -s -X PUT -H "$H" -H "X-Chunk-SHA256: $(sha256sum $f | cut -d' ' -f1)" \
       --data-binary @$f $B/transfers/$TID/chunks/$n; echo; done

# 3. resume status -> received_ranges like "0-4"
curl -s -H "$H" $B/transfers/$TID

# 4. complete -> 200 + file_id (409 lists missing ranges; 422 if the whole-file sha256 differs)
FID=$(curl -s -H "$H" -X POST $B/transfers/$TID/complete | python3 -c 'import sys,json; print(json.load(sys.stdin)["file_id"])')

# 5. download with Range (206), suffix, and a bad range (416)
curl -s -H "$H" -H 'Range: bytes=0-99'  -o /dev/null -D - $B/files/$FID | head -12
curl -s -H "$H" -H 'Range: bytes=-500'  -o /dev/null -w '%{http_code}\n' $B/files/$FID
curl -s -H "$H" -H 'Range: bytes=99999999-' -o /dev/null -w '%{http_code}\n' $B/files/$FID

# 6. signed link (ttl 1..3600, default 900), works WITHOUT the API key; revoke with DELETE
curl -s -H "$H" -H 'Content-Type: application/json' -X POST $B/files/$FID/links -d '{"ttl_seconds":300}'
#   -> {"link_id":..., "url":"http://.../d/<token>", ...}
curl -s -o /dev/null -w '%{http_code}\n' "<url>"                            # 200
curl -s -H "$H" -X DELETE $B/links/<link_id> -w '%{http_code}\n'            # 204 (or /files/{id}/links/{link_id})
curl -s -o /dev/null -w '%{http_code}\n' "<url>"                            # 403 immediately

# 7. quota
curl -s -H "$H" $B/tenants/me/usage
```

### Endpoints and status codes

| Endpoint | Success | Errors |
|---|---|---|
| `POST /transfers` | 201 | 401, 404 (body `tenant` is someone else), 409 `quota_exceeded`, 422 validation |
| `PUT /transfers/{id}/chunks/{n}` | 200 (`status: stored` or `already_received`) | 401, 404, 409 (different bytes for an accepted chunk / transfer not uploading), 422 (range, size, hash) |
| `GET /transfers/{id}` | 200 `received_ranges`, `received_chunk_indices`, counts | 401, 404 |
| `POST /transfers/{id}/complete` | 200 (also for repeat calls) | 404, 409 (missing chunks listed), 422 `sha256_mismatch` |
| `DELETE /transfers/{id}` | 204 (abort, releases reserved quota) | 404, 409 if completed |
| `GET /files/{id}` | 200 / 206 | 401, 404, 416 |
| `GET /files/{id}/info` | 200 | 401, 404 |
| `POST /files/{id}/links` | 201 | 404, 422 (`ttl_seconds` outside 1..3600) |
| `DELETE /files/{id}/links/{link_id}`, `DELETE /links/{link_id}` | 204 | 404 |
| `GET /d/{token}` | 200 / 206 | 403 (tampered, malformed, expired, revoked), 416 |
| `GET /tenants/me/usage` | 200 | 401 |

Error bodies: `{"detail": {"error": "<code>", "message": "..."}}` (validation errors use FastAPI's list format).
`received_ranges` has no spaces: `"0-41,43,45-60"` (as in the brief).

## 4. Architecture

```
client --HTTP--> FastAPI (1 uvicorn worker, 40 threads)
                   |-- routes/        thin HTTP layer (transfers, files, tenants)
                   |-- services/      transfers.py (state machine), quota.py, files.py (links)
                   |-- storage/       Storage interface + LocalStorage (volume). S3/MinIO plugs in here
                   |-- cleanup.py     asyncio sweeper started in the lifespan
                   |-- recovery.py    startup reconciliation after kill -9
                   `-- models.py      the schema (tenants, transfers, chunks, files, links)
PostgreSQL 16  = source of truth for state, quota and locks
Volume /data   = bytes only: tmp/ staging/<transfer_id>/chunk_<n> staging/<id>/.assembling_<attempt> objects/<file_id>
```

Rules the code lives by (details in `decisions.md`):
* One lock order everywhere: **transfer row, then tenant row.** Every mutation of a transfer takes `SELECT ... FOR UPDATE` on it.
* A chunk/object file is renamed into place **before** its DB row commits, so a row always implies a durable file.
  After a crash the only inconsistencies are orphan files, which `recover_on_startup` deletes.
* Memory per request is bounded: uploads stream to a spool file in ~64 KiB pieces; assembly uses one 256 KiB buffer.

## 5. Configuration

Every variable is documented in `.env.example`. The important ones: `DATABASE_URL`, `STORAGE_ROOT`,
`LINK_SIGNING_SECRET`, `TENANT_A_KEY`, `TENANT_B_KEY`, `CLEANUP_INTERVAL_SECONDS` (60) and
`ABANDONED_TIMEOUT_SECONDS` (3600; use `10` to watch cleanup happen).

```bash
# try cleanup quickly
ABANDONED_TIMEOUT_SECONDS=10 CLEANUP_INTERVAL_SECONDS=2 docker compose up -d app
```

## 6. Tests

`make test` runs 123 tests against a **real PostgreSQL** and a **real uvicorn server on a random port** (nothing mocked
in the concurrency tests): auth and cross-tenant 404s, validation, chunk 422/200/409, 8-parallel and same-chunk races,
compact ranges, streaming complete + SHA-256 422 + 6-way concurrent complete (exactly one assembly), Range 206/416/suffix/
ETag/If-Range, signed links (tamper, expiry, revocation), the 20-request quota race (6 of 20 succeed), cleanup, the
cleanup-vs-upload race (30 rounds), and crash recovery.

## 7. Deploying (public URL)

**Not done in this submission** (see `decisions.md`). Any host that can run two containers works (Fly.io, Render,
Railway, a VM with Docker): set `DATABASE_URL`, `LINK_SIGNING_SECRET`, real random `TENANT_*_KEY`s, mount a persistent
volume at `/data`, keep **one** instance, and set `PUBLIC_BASE_URL`. Free tiers usually cannot accept a 1 GiB upload or
enforce 256 MB; run `make load` locally for that evidence.

## 8. Packaging: ZIP and GitHub

```bash
make zip      # = bash scripts/make_submission_zip.sh -> imdx-track1-backend-submission.zip
```
The script packs only tracked / non-ignored files (so `.git`, `__pycache__`, `.pytest_cache`, `.ruff_cache`, `.env`,
`data/`, `.venv` are excluded) and refuses to build if it finds a `.env`, a key file or something that looks like a
credential. Manual equivalent:
`zip -r imdx-track1-backend-submission.zip . -x '.git/*' '.env' '*/__pycache__/*' '.pytest_cache/*' '.ruff_cache/*' '.venv/*' 'data/*'`

GitHub:
```bash
git init && git add . && git status        # check: .env must NOT be listed
git commit -m "IMDX Track 1 submission"
git branch -M main && git remote add origin https://github.com/<you>/<repo>.git && git push -u origin main
```
Before pushing, confirm the repo is **public** and that a fresh `git clone` followed by `make up` works.

## 9. Repository layout

```
app/            main.py config.py models.py db.py auth.py links.py http_range.py chunkmath.py
                cleanup.py recovery.py seed.py schemas.py errors.py clock.py context.py
  routes/       transfers.py files.py tenants.py
  services/     transfers.py quota.py files.py
  storage/      base.py (interface) local.py (volume implementation)
  ui/index.html optional test console
tests/          conftest.py helpers.py test_*.py
scripts/        load_test.py make_submission_zip.sh
Dockerfile docker-compose.yml Makefile .env.example decisions.md pyproject.toml requirements*.txt
```
