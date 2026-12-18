# decisions.md - IMDX Track 1 (Backend, Cloud & DevOps)

Only the backend is scored. `/ui` (`app/ui/index.html`) is an optional manual test console; the API does not depend on it.

**What was actually run (honest summary).** `pytest`: **123 passed** against a real PostgreSQL 16 server and a real
uvicorn server, on **Python 3.13** (the Dockerfile targets 3.12). `ruff check .`: clean. `scripts/load_test.py --mode local`:
**passed** with a real 1 GiB file, 8 parallel chunks, two `kill -9`s (one mid-upload, one inside `complete`), resume and
SHA-256 verification. **Not run:** anything involving Docker (`docker compose`, the Dockerfile build, `make up`, `make load`
against the 256 MB container) because the machine this was built on has no Docker daemon; the public deployment;
the UI in a real browser (its JavaScript was only syntax-checked with Node). See the tables at the end.

---

## Q1. From the last chunk arriving to the file being downloadable

Numbers from the load test: 1 GiB = 128 chunks of 8 MiB; assembly buffer 262144 bytes (`ASSEMBLY_BUFFER_BYTES`).

1. **Last chunk `PUT`** (`routes/transfers.py::put_chunk`): body streams into `tmp/upload_<random>` while a SHA-256 is
   updated; size and `X-Chunk-SHA256` are checked; `fsync`. Disk: `tmp/upload_x`.
2. Under `SELECT ... FOR UPDATE` on the transfer row (`services/transfers.py::store_chunk`) the spool is
   `os.replace`d to `staging/<transfer_id>/chunk_<n>` (+ directory fsync), then the `chunks` row is inserted and
   committed. Disk: `staging/<id>/chunk_0 ... chunk_127`.
3. **`POST /complete`** (`complete_transfer`): `BEGIN; SELECT transfer FOR UPDATE`. A second caller blocks here.
   If `status='completed'` it returns the stored file (idempotent). All 128 `chunks` rows must exist, else 409.
4. `LocalStorage.assemble` streams chunk 0..127 through one 256 KiB buffer into
   `staging/<id>/.assembling_<attempt_id>`, updating `hashlib.sha256()`, fsyncing every 32 MiB and at the end.
   Disk: chunks + `.assembling_*` (growing). Never more than ~256 KiB of file data in memory.
5. If the computed hash differs from the declared one: unlink `.assembling_*`, return 422, `ROLLBACK`.
   Disk and DB are exactly as before (transfer still `uploading`, chunks kept, quota still reserved).
6. **Match:** `LocalStorage.promote` does `os.replace(.assembling_<attempt> -> objects/<file_id>)` and fsyncs `objects/`.
   Disk: complete file under `objects/`, still **not referenced by anything**.
7. Same transaction: `INSERT files`, `transfers.status='completed'`, and **one** `UPDATE tenants SET
   reserved_bytes = reserved_bytes - size, used_bytes = used_bytes + size`; then **`COMMIT`**.
8. After commit: `rmtree staging/<id>` (best effort; leftovers are garbage that recovery deletes).

**Which instruction is atomic, and why.** The bytes become a complete file at the final name in one
`os.replace` (step 6): rename within one filesystem is atomic in POSIX, so no reader can ever open a half-written
`objects/<file_id>`. But *downloadable* means "reachable through the API", and every download path first reads
the `files` row (`services/files.py::get_file`/`resolve_link`). So the instant a file **becomes visible** is the
**`COMMIT` in step 7**. Order matters: rename first, commit second. A crash after step 6 and before step 7 leaves an
unreferenced object file (invisible; deleted by `recovery.py` at startup). The opposite order could leave a visible row
pointing at nothing. I tested this window for real: in `make load-local` the second `kill -9` landed 1.0 s into a
1.8 s assembly; after restart `objects/` was empty, no `.assembling_*` file remained, the transfer was `uploading`, and
`reserved_bytes` was still 1073741824.

## Q2. Quota reservation under 20 simultaneous requests

`services/quota.py::reserve` runs inside the `POST /transfers` transaction:
`SELECT ... FROM tenants WHERE id=? FOR UPDATE`, compute `available = quota - used - reserved`, raise 409 if
`size > available`, else `UPDATE tenants SET reserved_bytes = reserved_bytes + size`, insert the transfer, commit.

The 20 requests all hit the same tenant row, so they **queue on its row lock** and run one after another; each one
sees the counters as left by the previous committed one. There is no moment in which two requests read the same
"available". Test `tests/test_quota.py::test_twenty_simultaneous_reservations_exact`: 20 threads released by a barrier,
each asking for 300 MiB from Tenant A (2 GiB = 6.83 x 300 MiB) -> exactly **6 x 201 and 14 x 409**, `reserved_bytes
= 6 x 300 MiB`, 6 rows in `transfers`. Tenant B is a different row, so it never waits for tenant A.

**What the database guarantees that my code does not:**
1. *Mutual exclusion* of row-lock holders (`FOR UPDATE`) - my Python has no lock at all, and would be wrong with
   several workers or machines anyway.
2. *Atomic commit/rollback*: a request that fails after reserving (e.g. the insert fails) leaves no reservation.
3. *The CHECK constraints* in `models.py` (`reserved_bytes >= 0`, `used_bytes >= 0`,
   `used_bytes + reserved_bytes <= quota_bytes`): even if a future code path forgot the lock, the database refuses to
   store an over-allocated or negative tenant (`test_database_itself_refuses_over_allocation_and_negatives`).
"Never over-allocate, even for a moment" holds because the increment is only visible after commit and the check and
increment happen under the same lock.

## Q3. Cleanup versus upload race

Both sides take the same row lock on the transfer.
* **Upload side** (`store_chunk`): `SELECT transfer FOR UPDATE` -> rename chunk -> insert row -> set `last_activity_at`
  -> commit. The 16 MiB body has already been received into `tmp/` *before* the lock (`put_chunk` -> `_receive_body`), so the
  lock is held for a rename and a few statements, not a network transfer.
* **Cleanup side** (`cleanup.py::sweep_once`): `SELECT ... WHERE id=? AND status='uploading' AND last_activity_at <
  cutoff FOR UPDATE SKIP LOCKED`; then release `reserved_bytes` and delete the transfer row (chunk rows go by `ON DELETE
  CASCADE`) in one transaction; commit; only then delete `staging/<id>`.

Cases:
1. *Upload gets the lock first.* Cleanup's `SKIP LOCKED` skips the row (or, if it locks later, the re-checked
   `last_activity_at < cutoff` no longer matches because the upload refreshed it). The chunk is on disk and in the DB,
   the transfer lives, quota unchanged. Next sweep reconsiders it.
2. *Cleanup gets the lock first.* The upload's `FOR UPDATE` waits for cleanup's commit, then finds **no row** -> 404.
   Nothing was written: the chunk file is only renamed *after* the lock, and the spool is deleted in `finally`.
   `reserved_bytes` was reduced exactly once, by cleanup. If the upload arrives after the commit but before the
   `rmtree`, it also gets 404 (no row), so it cannot recreate the staging directory.
3. *Crash between cleanup's commit and `rmtree`:* only an orphan directory, removed by `recover_on_startup`.

Who wins is whoever gets the row lock first; both outcomes are valid and both are safe. How I know:
`tests/test_cleanup_and_recovery.py::test_cleanup_vs_upload_race_invariant` runs 30 rounds with the PUT and the sweep
released by a barrier, and asserts that each round ends in exactly one of two states: (A) chunk byte-identical on disk,
transfer alive, `reserved_bytes` = size; (B) PUT got 404, transfer gone, no staging dir, no spool, `reserved_bytes` = 0.
Plus deterministic tests for the lock itself (`test_cleanup_skips_a_transfer_whose_row_is_locked`) and for both orderings.
I did not record how many of the 30 rounds each side won, so I make no claim about the split. A deliberate deviation
from "FOR UPDATE for the whole upload": holding the lock during the body would serialise the 8 parallel chunks; receiving
into a private spool first keeps them parallel while preserving the same safety argument.

## Q4. What the link signature covers

`links.py`: `token = b64url(payload) + "." + b64url(HMAC_SHA256(LINK_SIGNING_SECRET, payload))` with
`payload = "<link_id>|<file_id>|<tenant_id>|<exp_epoch>"` (all four fields, exactly as stored in the DB row).
Verification uses `hmac.compare_digest`, then the DB row is also checked (exists, not revoked, `expires_at` in the
future, and `file_id`/`tenant_id` equal the signed values). Every failure is the same generic 403.

Attacks if one field were left out:
* **`file_id`**: a legitimate holder of a link to *their* file edits the file id to someone else's file and keeps the
  signature -> cross-file, even **cross-tenant** read. This is the worst omission.
* **`exp_epoch`**: the holder edits the expiry far into the future -> an effectively immortal link. (Today the DB
  `expires_at` would still stop it; the signature is what makes that a second, independent barrier.)
* **`tenant_id`**: a forged tenant claim; matters for any code that trusts the token's tenant instead of the DB.
* **`link_id`**: the token could be re-pointed at a different link row, defeating per-link revocation (revoking link X
  would not stop a token whose `link_id` was rewritten to link Y of the same file).
Tested: `test_token_cannot_be_repointed_to_another_file` (edited `file_id`, old signature -> 403; correct payload signed
with another secret -> 403), `test_tampered_tokens_403` (bit flips, truncation, extra segments), expiry with both a faked
clock and a real 1 s TTL, revocation, and a spy proving `hmac.compare_digest` is the comparison used.
Known limit: a link already streaming when it is revoked finishes that response; new requests fail immediately.

## Q5. What breaks first at 10,000 concurrent transfers

**Reasoned from the code, not measured** - I did not run a 10,000-transfer test.
1. **The thread pool and DB pool (first).** The app is sync code in a 40-thread pool with a 20+20 connection pool
   (`db.py`). `complete` holds a thread *and* a connection *and* a row lock for the whole assembly (1.8 s for 1 GiB on my
   disk), and a PUT queued behind it holds its own. With thousands of simultaneous requests, requests queue for a thread
   or a connection (`pool_timeout` 30 s -> 500s) long before CPU or RAM is exhausted. Postgres' own `max_connections`
   (100) is next if I just enlarged the pool; I would put PgBouncer in front and make `complete` a background job
   (`status='assembling'`, committed, polled by the client) so no connection is held during I/O.
2. **Disk fsync IOPS on the single volume.** Every chunk costs two fsyncs (spool file, directory) plus the assembly.
3. **Hot rows:** `POST /transfers` serialises per tenant on the tenant row (microseconds each, fine for thousands/s) but
   one huge tenant is a single hot row; `complete` also updates it.
4. Only then memory (a streaming PUT holds ~64 KiB + one file descriptor) and `ulimit -n`.
5. Operationally: one uvicorn worker, one local volume, in-process sweeper and startup recovery that assume a single
   instance. Scaling out needs shared object storage (S3/MinIO via `app/storage/`), a Postgres advisory lock around the
   sweeper/recovery, and the database as the only coordinator (which the lock design already assumes).

---

## AI log

Tool: Claude (Sonnet 5.5) generated this code base from a long specification prompt. **I must be able to explain every
line; these entries are the real defects from this build** (found by running the tests, or by reviewing the draft).
*Student: read each entry, verify it against the code, and add your own prompts/mistakes if there were others.*

**Main things asked:** (1) design a resumable chunked-upload service for the brief with PostgreSQL row locks;
(2) write tests for every requirement against a real database; (3) a 1 GiB `kill -9` load script; (4) README/decisions.

1. **Timezone-dependent output (wrong).** The first version returned `created_at` using `.isoformat()` on whatever
   `datetime` it had. The first `complete` returned `...+00:00` (Python's UTC object) but a repeated `complete` re-read
   the row and returned `...+05:30` (the Postgres session timezone), so "idempotent" responses were not identical.
   *Caught by* `test_complete_twice_is_idempotent` failing. *Fix:* `file_dict`/`get_status` convert with
   `.astimezone(UTC)` (`services/transfers.py`).
2. **Object left behind on a failed commit (unsafe, caught in review).** The draft of `complete_transfer` set its
   `result` variable *before* the transaction committed and used `result is None` to decide whether to delete the
   already-promoted `objects/<file_id>`. If the COMMIT itself failed, the file would have been kept with no DB row (an
   orphan holding disk space). *Fix:* a `committed` flag set only after the `with` block exits.
   *Honest limit:* `test_failure_after_promote_removes_object` injects the failure inside the transaction (a failing
   `commit_reservation`), not at the COMMIT statement, so the exact COMMIT-failure path has no automated test; startup
   recovery would delete such an orphan anyway.
3. **Incomplete recovery report + a wrong test URL (incomplete).** `recover_on_startup` initially returned a dict
   containing zero counters (`{'spool_files_removed': 0}`) even on a healthy system, so "a no-op recovery changes nothing"
   could not be asserted; fixed to report only non-zero fixes. In the same run an AI-written test used the URL `/d/.`
   which the HTTP client normalised away (404 instead of 403) - a test bug, not a server bug; removed that case.
4. *Spec mismatch noticed:* the prompt text showed `received_ranges` as `"0-41, 43, 45-60"` while the brief PDF shows
   `"0-41,43,45-60"`. I followed the PDF (no spaces).

---

## Requirements table

Status legend: Met / Partly Met / Not Met / Not Attempted. "Run" = executed in this build environment
(Python 3.13, local PostgreSQL 16, no Docker).

| Req | What | Evidence | Status |
|---|---|---|---|
| 0 | X-API-Key, 2 seeded tenants, 401, cross-tenant 404 | `tests/test_auth_tenancy.py` (14 tests, run) | **Met** |
| 1 | Start transfer + full validation + atomic reservation | `tests/test_start_and_chunks.py` (validation matrix, 201 body, lowercase sha), run | **Met** |
| 2 | Chunk PUT: 422 hash/size/range, 200 duplicate, 409 conflict, out-of-order, 8 parallel, same-instant race | `tests/test_start_and_chunks.py` incl. barrier races with real threads, run | **Met** |
| 3 | Resume status with compact ranges | `test_compress_ranges`, `test_resume_status_ranges`, run | **Met** |
| 4 | Streaming complete, SHA check, atomic publish, concurrent complete = one assembly | `tests/test_complete.py` (6-way concurrent complete counts `assemble` calls = 1; tracemalloc peak < 2 MiB for a 24 MiB assembly), run. 1 GiB assembly in 1.8 s with peak RSS 80 MB in `make load-local`. **The 256 MB container limit itself was not exercised** (no Docker) | **Partly Met** (logic + 1 GiB run Met; 256 MB cgroup unverified) |
| 5 | Range download 206/416, suffix, ETag, If-Range | `tests/test_download_and_links.py` (parser unit tests + e2e), 1 GiB byte-exact download in load test, run | **Met** |
| 6 | Signed links, expiry, tamper, revoke, constant-time | `tests/test_download_and_links.py`, run | **Met** |
| 7 | Quota usage endpoint, atomic reservation under 20 requests | `tests/test_quota.py` (6 of 20 succeed, 14 x 409), run | **Met** |
| 8 | Abandoned cleanup + upload-vs-cleanup race | `tests/test_cleanup_and_recovery.py` (30-round race, SKIP LOCKED, background loop with 0.2 s interval), run | **Met** |
| 9 | Crash safety / `kill -9` / recovery | Real SIGKILL of a local uvicorn process mid-upload and mid-complete (`make load-local`, passed); 4 recovery tests that fabricate each crash leftover. **Not tested:** power loss (page cache is never lost on SIGKILL), and the Docker variant | **Partly Met** |
| T1 | Postgres + files on a volume | local filesystem under `STORAGE_ROOT`, Docker volume `imdx_data` in compose (compose **not run**) | **Partly Met** |
| T2 | Docker Compose, `mem_limit: 256m`, healthchecks | `docker-compose.yml`, `Dockerfile` written; **never executed here** | **Partly Met (not run)** |
| T3 | Deployed to a public URL | not deployed | **Not Attempted** |
| T4 | `make run/test/lint/load` | `make lint` and `make test` (with `SKIP_DB=1` and a local Postgres) were run from the unpacked zip; the load script was run directly as `load_test.py --mode local`. `make run`, `make load-local` and `make load` (Docker) were not run through Make | **Partly Met** |
| T5 | decisions.md Q1-Q5, AI log, both tables | this file | **Met** |
| T6 | Clean-clone run from README | zip unpacked into an empty directory, fresh venv created by `make`, `ruff` clean and 123 tests passed; the README curl tour was also executed against a live server; the `docker compose` path was not run | **Partly Met** |
| T7 | Optional test UI at `/ui` | served and fetched by tests; JS syntax-checked with Node; **not tried in a browser** | **Partly Met** (unscored) |

## Stand-ins and assumptions

| Item | What I did | What a real system needs |
|---|---|---|
| Docker / compose | Written, never run (no daemon available) | Run `make up`, `make load` once and keep the output |
| Python version | Tested on 3.13; image uses 3.12 | CI matrix on 3.12 |
| `kill -9` | SIGKILL of a process on one machine | Power-cut / VM-kill testing, disks with write caches; the fsync + dir-fsync calls are there but unproven |
| Public URL | None | Hosted instance with a persistent volume and TLS |
| API keys | Static dev keys in the README; only SHA-256 stored | Random per-tenant keys, rotation, admin API, rate limiting |
| Tenant creation | Two tenants seeded from env at startup | Admin endpoint / IaC; quota changes through the DB |
| Link signing secret | Env var, dev value in `.env.example` | Secret manager, rotation (key id in the token) |
| Schema management | `Base.metadata.create_all` under an advisory lock | Alembic migrations |
| Object storage | Local volume behind `app/storage/Storage` | S3/MinIO implementation of the same interface |
| Single instance | Recovery + sweeper assume one app per volume; 1 uvicorn worker | Advisory locks / leader election, shared storage |
| Time | Python `clock.utcnow()` on the app host | Database time if several app nodes run |
| Recovery depth | Verifies chunk existence and **size**, not content hash (complete re-verifies the whole file) | Optional full re-hash pass in the background |
| Whole-hash mismatch | 422, transfer stays `uploading`, chunks kept; chunk content cannot be replaced (409 rule) so the client's repair path is `DELETE /transfers/{id}` and restart (quota released) | A "reset chunk" endpoint if product wants partial repair |
| `complete` is synchronous | Holds a thread, a DB connection and the row lock during assembly (1.8 s per GiB here) | Async job with an `assembling` state for multi-GiB files |
| Concurrent PUT during `complete` | Waits for the row lock (max 30 s, then 503 `Retry-After` - the 503 path is written but **not tested**), then gets 409 | Same, or reject immediately with an `assembling` status |
| Quota exceeded status | 409 `quota_exceeded` (brief allows 409 or 422) | - |
| `tenant` body field | Optional; naming a different tenant (by id or name) -> 404 | Probably drop the field |
| Multi-range / non-`bytes` Range | -> 416 (RFC would also allow ignoring the header; the brief asks for 416) | `multipart/byteranges` |
| Unauthenticated routes | `/d/{token}`, `/healthz`, `/ui` (static) | Health on a separate internal port |
| First chunk upload status | 200 for first store and for duplicates (body says `stored` / `already_received`) | - |
| Load test | One client, localhost, no network faults, tenant B (5 GiB) | Multi-client, lossy network, soak test |
| Concurrency numbers (10k) | Reasoned in Q5, not measured | Load test with k6/Locust |
| Test data | All synthetic (`random`/`os.urandom`) | - |
