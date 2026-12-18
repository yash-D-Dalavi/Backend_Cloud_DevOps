# IMDX Track 1 — Resumable, Multi-Tenant Chunked File Transfer

![python](https://img.shields.io/badge/python-3.12-blue) ![fastapi](https://img.shields.io/badge/FastAPI-async-009688) ![postgres](https://img.shields.io/badge/PostgreSQL-16-336791) ![tests](https://img.shields.io/badge/tests-123%20passing-brightgreen) ![docker](https://img.shields.io/badge/docker-compose%20%2B%20256MB%20limit-2496ED)

> **IMDX Internship — Track 1: Backend, Cloud & DevOps** (Tecmotiv Solutions Pvt. Ltd.)
> A production-minded HTTP service for sending **multi-gigabyte files** over unreliable networks: chunked, resumable,
> integrity-verified, quota-enforced, tenant-isolated, and **consistent even if the server is `kill -9`'d at any instant**.

**Only the backend is scored.** `/ui` is an optional single-file test console (plain HTML/JS) for manual poking.
Design answers (Q1–Q5), the AI log, the requirements table and the stand-ins table live in **[`decisions.md`](decisions.md)**.

---

## Table of contents
1. [What it does](#1-what-it-does)
2. [Verified results (what was really run)](#2-verified-results-what-was-really-run)
3. [Quick start](#3-quick-start)
4. [Seeded tenants & API keys](#4-seeded-tenants--api-keys)
5. [API reference + curl tour](#5-api-reference--curl-tour)
6. [Architecture](#6-architecture)
7. [How the hard parts work](#7-how-the-hard-parts-work)
8. [Configuration](#8-configuration)
9. [Testing](#9-testing)
10. [Deploying](#10-deploying)
11. [Packaging: ZIP & GitHub](#11-packaging-zip--github)
12. [Repository layout](#12-repository-layout)
13. [Known limits & honesty](#13-known-limits--honesty)

---

## 1. What it does

| # | Capability | One-line summary |
|---|---|---|
| 0 | **Auth & tenancy** | `X-API-Key` → exactly one tenant. Another tenant's ids return **404** (existence never leaks). |
| 1 | **Start transfer** | Full validation (1–16 MiB chunks, safe filename, 64-hex sha256) + **atomic quota reservation**. |
| 2 | **Chunk upload** | Any order, up to 8 parallel, per-chunk SHA-256, exact sizes, idempotent retries (`200`), conflicts (`409`). |
| 3 | **Resume** | `received_ranges` like `"0-41,43,45-60"` tells the client exactly what to resend. |
| 4 | **Complete** | Streams chunks through a **256 KiB buffer** (never the whole file in RAM), verifies whole-file SHA-256, publishes atomically, exactly-once under concurrency. |
| 5 | **Range download** | `bytes=a-b`, `a-`, `-n`, `416` + `Content-Range: bytes */N`, strong `ETag`, `If-Range`. |
| 6 | **Signed links** | HMAC-SHA256 tokens, constant-time compare, TTL ≤ 3600 s, instant revocation, no API key needed. |
| 7 | **Quotas** | Per-tenant, stored in DB. 20 simultaneous reservations → exactly the ones that fit succeed. |
| 8 | **Abandoned cleanup** | Background sweeper with `FOR UPDATE SKIP LOCKED`; race-safe against in-flight chunks. |
| 9 | **Crash safety** | Write-then-rename ordering + startup reconciliation (`recover_on_startup`). |

## 2. Verified results (what was really run)

| Check | Result |
|---|---|
| `pytest` (real PostgreSQL 16 + real uvicorn server, nothing mocked in concurrency tests) | **123 passed** (Python 3.13) |
| `ruff check .` | clean |
| 1 GiB load test (`scripts/load_test.py --mode local`) | **PASSED** — 128 × 8 MiB chunks, 8 parallel, out of order |
| `kill -9` mid-upload → restart → resume only missing chunks | **PASSED** (no acknowledged chunk lost) |
| `kill -9` **during the 1 GiB assembly** (landed at 1.0 s of a 1.8 s assembly) | **PASSED** — no object visible, no `.assembling_*` left, status `uploading`, quota still reserved |
| Full download SHA-256 + `ETag` + 3 Range forms + signed link | byte-identical |
| Peak server RSS during 1 GiB assembly | **≈ 80 MB** |
| 20 simultaneous `POST /transfers` (300 MiB each vs 2 GiB quota) | **6 × 201, 14 × 409**, zero over-allocation |
| README curl tour, clean unzip + fresh venv + `make lint` + `make test` | passed |

**Not run in the build environment (no Docker daemon there):** `docker compose`, the Dockerfile build, `make load`
against the real 256 MB cgroup, public deployment, and the UI in a browser. Run `make up && make load` once on your
machine — the compose file and script are written for exactly that. See [§13](#13-known-limits--honesty).

## 3. Quick start

Prerequisites: Docker (Compose plugin), `make`, Python 3 (for `make test/lint/load`).

```bash
git clone <your-repo-url> imdx-track1 && cd imdx-track1
make up        # Postgres 16 + app (mem_limit 256m), waits until healthy
curl http://localhost:8000/healthz     # {"status":"ok"}
# Swagger: http://localhost:8000/docs     Test console: http://localhost:8000/ui
```

No `.env` needed — every variable has a dev default in `docker-compose.yml`. Customise with `cp .env.example .env`.

| Command | What it does |
|---|---|
| `make up` / `make down` | start / stop (`down` also deletes volumes) |
| `make run` | run the app on the host (starts only the db container) |
| `make test` | 123 pytest tests against the compose Postgres |
| `make lint` | `ruff check .` |
| `make load` | **1 GiB** upload, `kill -9` the **real 256 MB container** mid-upload and again mid-`complete`, resume, verify SHA-256 + Range (fresh volumes each run) |
| `make load-local` | same script with a local uvicorn process |
| `make zip` | build `imdx-track1-backend-submission.zip` |

No Docker? `make env`, edit `DATABASE_URL` / `TEST_DATABASE_URL` in `.env`, then `SKIP_DB=1 make run` / `SKIP_DB=1 make test`
(the test database is created automatically; the role needs `CREATEDB`).

## 4. Seeded tenants & API keys

Inserted **idempotently** at every startup (`app/seed.py`). Quotas live in the DB and are never overwritten by a restart.
These are **development-only, non-secret** keys.

| Tenant id | Name | `X-API-Key` | Quota |
|---|---|---|---|
| `tenant-a` | Tenant A | `dev-key-tenant-a` | 2147483648 (2 GiB) |
| `tenant-b` | Tenant B | `dev-key-tenant-b` | 5368709120 (5 GiB) |

Override with `TENANT_A_KEY` / `TENANT_B_KEY`. Only the **SHA-256 of the key** is stored. `LINK_SIGNING_SECRET` has no
built-in default (≥ 16 chars); compose and `.env.example` supply a dev value.

Unauthenticated **by design**: `GET /d/{token}` (the signed token *is* the credential), `GET /healthz` (liveness only),
`GET /ui` (static page, contains no data). Everything else requires `X-API-Key`.

## 5. API reference + curl tour

| Endpoint | Success | Errors |
|---|---|---|
| `POST /transfers` | `201` | `401`, `404` (body `tenant` is another tenant), `409 quota_exceeded`, `422` |
| `PUT /transfers/{id}/chunks/{n}` | `200` (`stored` / `already_received`) | `401`, `404`, `409` (different bytes / not uploading), `422` (range, size, hash) |
| `GET /transfers/{id}` | `200` ranges + counts | `401`, `404` |
| `POST /transfers/{id}/complete` | `200` (repeat calls too) | `404`, `409` (missing chunks listed), `422 sha256_mismatch` |
| `DELETE /transfers/{id}` | `204` (abort, releases quota) | `404`, `409` if completed |
| `GET /files/{id}` | `200` / `206` | `401`, `404`, `416` |
| `GET /files/{id}/info` | `200` | `401`, `404` |
| `POST /files/{id}/links` | `201` | `404`, `422` (ttl outside 1..3600) |
| `DELETE /files/{id}/links/{link_id}` · `DELETE /links/{link_id}` | `204` | `404` |
| `GET /d/{token}` | `200` / `206` | `403` (tampered / malformed / expired / revoked), `416` |
| `GET /tenants/me/usage` | `200` `{tenant_id,name,quota_bytes,used_bytes,reserved_bytes,available_bytes}` | `401` |

Error body: `{"detail": {"error": "<code>", "message": "..."}}`.

```bash
K=dev-key-tenant-a; H="X-API-Key: $K"; B=http://localhost:8000
head -c 5000000 /dev/urandom > /tmp/demo.bin
SHA=$(sha256sum /tmp/demo.bin | cut -d' ' -f1)

# 1. start → 201 + transfer_id
TID=$(curl -s -H "$H" -H 'Content-Type: application/json' -X POST $B/transfers \
  -d "{\"tenant\":\"tenant-a\",\"filename\":\"demo.bin\",\"size_bytes\":5000000,\"sha256\":\"$SHA\",\"chunk_size\":1048576}" \
  | python3 -c 'import sys,json; print(json.load(sys.stdin)["transfer_id"])')

# 2. upload chunks (any order, ≤ 8 parallel)
mkdir -p /tmp/chunks && split -b 1048576 -d -a 3 /tmp/demo.bin /tmp/chunks/c_
for f in /tmp/chunks/c_*; do n=$((10#${f##*_}))
  curl -s -X PUT -H "$H" -H "X-Chunk-SHA256: $(sha256sum $f | cut -d' ' -f1)" --data-binary @$f $B/transfers/$TID/chunks/$n; echo; done

# 3. resume status → "received_ranges": "0-4"
curl -s -H "$H" $B/transfers/$TID

# 4. complete → 200 + file_id
FID=$(curl -s -H "$H" -X POST $B/transfers/$TID/complete | python3 -c 'import sys,json; print(json.load(sys.stdin)["file_id"])')

# 5. Range: 206, suffix, and 416
curl -s -H "$H" -H 'Range: bytes=0-99' -o /dev/null -D - $B/files/$FID | head -12
curl -s -H "$H" -H 'Range: bytes=-500' -o /dev/null -w '%{http_code}\n' $B/files/$FID            # 206
curl -s -H "$H" -H 'Range: bytes=99999999-' -o /dev/null -w '%{http_code}\n' $B/files/$FID       # 416

# 6. signed link → works WITHOUT API key; revoke → 403 immediately
curl -s -H "$H" -H 'Content-Type: application/json' -X POST $B/files/$FID/links -d '{"ttl_seconds":300}'
curl -s -o /dev/null -w '%{http_code}\n' "<url>"                      # 200
curl -s -H "$H" -X DELETE $B/links/<link_id> -w '%{http_code}\n'      # 204
curl -s -o /dev/null -w '%{http_code}\n' "<url>"                      # 403

# 7. quota
curl -s -H "$H" $B/tenants/me/usage
```

## 6. Architecture

```mermaid
flowchart LR
    C[Client / curl / UI] -->|HTTP + X-API-Key| API
    subgraph APP["App container - 1 uvicorn worker - mem_limit 256m"]
        API[FastAPI routes<br/>thin HTTP layer]
        SVC[services/<br/>transfers - quota - files]
        STO[storage/<br/>Storage interface]
        SW[cleanup.py<br/>asyncio sweeper]
        REC[recovery.py<br/>startup reconciliation]
        API --> SVC --> STO
        SW --> SVC
    end
    SVC -->|row locks, CHECK constraints| PG[(PostgreSQL 16<br/>source of truth)]
    STO -->|tmp / staging / objects| VOL[(Docker volume /data)]
    REC --> PG
    REC --> VOL
    STO -.->|swap implementation| S3[(S3 / MinIO)]
```

**Layers:** `routes/` parse & return → `services/` hold all rules and transactions → `storage/` is the *only* code that
touches bytes (so S3/MinIO is a drop-in: implement `Storage`). PostgreSQL is the single coordinator.

### On-disk layout (one filesystem, so `os.replace` is an atomic rename)

```
/data
├── tmp/      upload_<random>                       request bodies still being received
├── staging/  <transfer_id>/chunk_<n>               accepted chunks
│             <transfer_id>/.assembling_<attempt>   the file being assembled (temp)
└── objects/  <file_id>                             final, immutable files
```

### Data model

```mermaid
erDiagram
    TENANTS ||--o{ TRANSFERS : owns
    TENANTS ||--o{ FILES : owns
    TRANSFERS ||--o{ CHUNKS : has
    FILES ||--o{ LINKS : "signed links"
    TENANTS {
        string id PK
        string api_key_hash
        bigint quota_bytes
        bigint used_bytes
        bigint reserved_bytes
    }
    TRANSFERS {
        string id PK
        string status "uploading | completed"
        bigint size_bytes
        string sha256
        int chunk_size
        int total_chunks
        timestamptz last_activity_at
    }
    CHUNKS { string transfer_id PK
        int idx PK
        string sha256 }
    FILES { string id PK
        string sha256
        bigint size_bytes }
    LINKS { string id PK
        timestamptz expires_at
        timestamptz revoked_at }
```

DB `CHECK` constraints: `used_bytes >= 0`, `reserved_bytes >= 0`, `used_bytes + reserved_bytes <= quota_bytes`.

### Transfer lifecycle

```mermaid
stateDiagram-v2
    [*] --> uploading: POST /transfers (reserve quota)
    uploading --> uploading: PUT chunk / failed complete (422, 409)
    uploading --> completed: POST /complete (hash OK)
    uploading --> [*]: DELETE or abandoned cleanup (release quota)
    completed --> [*]
```

## 7. How the hard parts work

### 7.1 Complete: from last chunk to downloadable (Q1 in `decisions.md`)

```mermaid
sequenceDiagram
    participant Cl as Client
    participant A as App
    participant DB as PostgreSQL
    participant FS as Volume
    Cl->>A: POST /transfers/{id}/complete
    A->>DB: BEGIN; SELECT transfer FOR UPDATE
    Note over A,DB: a 2nd concurrent caller blocks here, then returns the same file
    A->>DB: all chunk rows present?
    A->>FS: stream chunks → .assembling_attempt (256 KiB buffer, sha256, fsync)
    alt hash differs
        A->>FS: delete .assembling_attempt
        A-->>Cl: 422 (transfer stays uploading)
    else hash matches
        A->>FS: os.replace(.assembling → objects/file_id) + fsync dir
        A->>DB: INSERT file; status=completed; reserved→used (one UPDATE)
        A->>DB: COMMIT   ← file becomes visible here
        A->>FS: rmtree staging/id
        A-->>Cl: 200 file metadata
    end
```

* **Bytes become a complete file** in one atomic `os.replace`.
* **The file becomes *visible*** at the DB `COMMIT` (every download path reads the `files` row first).
* Order = rename first, commit second → a row **always implies** a durable file; a crash in between leaves only an
  invisible orphan that recovery deletes.

### 7.2 Quota without over-allocation (Q2)
`POST /transfers` does `SELECT tenants … FOR UPDATE` → check `quota − used − reserved ≥ size` → increment
`reserved_bytes` → insert → commit. Concurrent requests queue on the tenant row. The `CHECK` constraints are the
database-level backstop if code ever forgets the lock.

### 7.3 Cleanup vs. upload race (Q3)
Both sides lock the **same transfer row**. Whoever gets it first wins, and both outcomes are safe:
* upload first → cleanup `SKIP LOCKED`s it (and the re-checked `last_activity_at` no longer matches);
* cleanup first → the chunk finds no row → `404`, nothing written, quota released exactly once.

The chunk body is received into `tmp/` *before* taking the lock, so the lock covers a rename, not a 16 MiB network
transfer — keeping 8 parallel uploads truly parallel. Lock order everywhere: **transfer row → tenant row** (no deadlocks).

### 7.4 Signed links (Q4)
`token = b64url(payload) "." b64url(HMAC_SHA256(secret, payload))`, `payload = link_id|file_id|tenant_id|exp_epoch`.
Verified with `hmac.compare_digest`; then the DB row is also checked (exists, not revoked, not expired, ids match).
All failures give one generic `403`.

### 7.5 Crash safety
Write ordering: chunk/object file renamed into place **before** its row commits; cleanup deletes rows **before** files.
So after `kill -9` the only possible inconsistencies are orphan files. `recover_on_startup` (before serving traffic):
clears `tmp/`, removes `.assembling_*`, orphan chunk files/objects and orphan staging dirs, drops chunk rows whose file
is missing or wrong-sized (client simply resends), and **recomputes** `used_bytes` / `reserved_bytes` from the source of truth.

### 7.6 Memory discipline (256 MB container, 1 GiB file)
Uploads stream to a spool file in ~64 KiB pieces; assembly and downloads use one 256 KiB buffer; a periodic `fsync` keeps
dirty pages bounded. Unit test: assembling 24 MiB peaks below 2 MiB of Python allocations.

## 8. Configuration

Every variable is documented in `.env.example`.

| Variable | Default | Meaning |
|---|---|---|
| `DATABASE_URL` | – (required) | `postgresql+psycopg://user:pw@host:5432/db` |
| `STORAGE_ROOT` | `./data` (`/data` in Docker) | volume root |
| `LINK_SIGNING_SECRET` | – (required, ≥16 chars) | HMAC key for links |
| `TENANT_A_KEY` / `TENANT_B_KEY` | dev keys | seeded API keys |
| `TENANT_A_QUOTA_BYTES` / `TENANT_B_QUOTA_BYTES` | 2 GiB / 5 GiB | seeded quotas |
| `CLEANUP_INTERVAL_SECONDS` | `60` | sweeper period |
| `ABANDONED_TIMEOUT_SECONDS` | `3600` | idle time before a transfer is deleted (use `10` to test) |
| `ASSEMBLY_BUFFER_BYTES` / `DOWNLOAD_BUFFER_BYTES` | `262144` | streaming buffers |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | `20` / `20` | pool (≈ the 40 worker threads) |
| `PUBLIC_BASE_URL` | empty | base for generated links |
| `ENABLE_UI` / `LOG_LEVEL` | `true` / `INFO` | misc |

```bash
# watch cleanup happen in ~10 s
ABANDONED_TIMEOUT_SECONDS=10 CLEANUP_INTERVAL_SECONDS=2 docker compose up -d app
```

## 9. Testing

`make test` → **123 tests**, real PostgreSQL, real uvicorn on a random port, real threads.

| File | Covers |
|---|---|
| `test_auth_tenancy.py` | 401s, cross-tenant 404 on every endpoint, identical 404 bodies, idempotent seeding |
| `test_start_and_chunks.py` | validation matrix, 422/200/409, exact sizes, out-of-order, **8-parallel**, same-instant same-chunk races, compact ranges |
| `test_complete.py` | streaming assembly, SHA-256 422 + resumable, **6-way concurrent complete = exactly one assembly**, memory bound, failure-after-promote cleanup |
| `test_download_and_links.py` | Range parser (valid/invalid), 206/416/suffix, ETag, If-Range, link tamper/expiry/revocation, constant-time compare |
| `test_quota.py` | usage endpoint, **20-request race (6 succeed)**, DB CHECK constraints |
| `test_cleanup_and_recovery.py` | sweeper, `SKIP LOCKED`, **30-round cleanup-vs-upload race**, background loop, crash-leftover recovery, restart persistence |

## 10. Deploying

**Not deployed in this submission** (stated honestly in `decisions.md`). Any host that runs two containers works
(Fly.io, Render, Railway, a VM): set `DATABASE_URL`, `LINK_SIGNING_SECRET`, real random `TENANT_*_KEY`s, mount a
persistent volume at `/data`, run **one** instance, set `PUBLIC_BASE_URL`. Free tiers often reject 1 GiB bodies or
can't enforce 256 MB — use `make load` locally for that evidence.

## 11. Packaging: ZIP & GitHub

```bash
make zip   # → imdx-track1-backend-submission.zip (excludes .git, caches, .env, data/, .venv; aborts if it finds secrets)
```
```bash
git init && git add . && git status      # .env must NOT be listed
git commit -m "IMDX Track 1 submission"
git branch -M main && git remote add origin https://github.com/<you>/<repo>.git && git push -u origin main
```
Make the repo **public**, then verify a fresh `git clone` + `make up` works.

## 12. Repository layout

```
app/            main.py config.py models.py db.py auth.py links.py http_range.py chunkmath.py
                cleanup.py recovery.py seed.py schemas.py errors.py clock.py context.py
  routes/       transfers.py files.py tenants.py
  services/     transfers.py quota.py files.py
  storage/      base.py (interface)  local.py (volume implementation)
  ui/index.html optional test console
tests/          conftest.py helpers.py test_*.py
scripts/        load_test.py  make_submission_zip.sh
Dockerfile  docker-compose.yml  Makefile  .env.example  decisions.md  pyproject.toml  requirements*.txt
```

## 13. Known limits & honesty

* Docker path, public URL and browser UI were **not executed** in the build environment (see §2).
* `kill -9` ≠ power loss: the OS page cache survives SIGKILL, so the `fsync` calls are present but unproven.
* `complete` is synchronous (holds a thread, a DB connection and the row lock for ~1.8 s per GiB here) — at very high
  concurrency this is the first bottleneck (Q5, reasoned, not measured).
* A whole-file hash mismatch leaves the transfer `uploading`; because accepted chunks can't be replaced (409 rule), the
  repair path is `DELETE /transfers/{id}` and restart.
* One app instance per volume (recovery + sweeper assume it); scale-out needs S3/MinIO + advisory locks.
* Tested on Python 3.13; the image targets 3.12.

Full tables of requirements, evidence and stand-ins: **[`decisions.md`](decisions.md)**.
