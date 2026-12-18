#!/usr/bin/env python3
"""End-to-end 1 GiB crash/resume test. Run via `make load` (docker) or `make load-local`.

What it does (all against the live HTTP API):
  1. generate a random 1 GiB file on disk and its SHA-256
  2. POST /transfers, upload chunks with 8 parallel workers in random order
  3. SIGKILL the server when ~40% of the chunks are in (kill -9, no graceful shutdown)
  4. restart the server, GET /transfers/{id}, upload ONLY the missing chunks
  5. POST /complete and SIGKILL the server again while the 1 GiB assembly is running
  6. restart, check nothing partial is visible and quota is still correct, complete again
  7. download the whole file through the API, verify SHA-256, spot-check Range requests

Modes: docker (docker compose kills/restarts the `app` container, which has mem_limit 256m)
       local  (spawns uvicorn as a child process and kills it)

It prints [REAL] for things actually measured and [SIMULATED] for stand-ins.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

MIB = 1024 * 1024
KEY = os.environ.get("LOAD_API_KEY", "dev-key-tenant-b")  # tenant B has 5 GiB


def real(msg: str) -> None:
    print(f"[REAL]      {msg}", flush=True)


def sim(msg: str) -> None:
    print(f"[SIMULATED] {msg}", flush=True)


def step(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


class Server:
    """Start / hard-kill / restart controller for the two modes."""

    def __init__(self, mode: str, base_url: str, port: int):
        self.mode, self.base_url, self.port = mode, base_url, port
        self.proc: subprocess.Popen | None = None
        self.local_root = Path(tempfile.mkdtemp(prefix="imdx-load-"))

    # -- lifecycle
    def start(self) -> None:
        if self.mode == "docker":
            subprocess.run(["docker", "compose", "up", "-d", "--wait", "app"], check=True)
        else:
            env = {
                **os.environ,
                "STORAGE_ROOT": str(self.local_root),
                "LINK_SIGNING_SECRET": os.environ.get("LINK_SIGNING_SECRET", "load-test-secret-0123456789"),
                "DATABASE_URL": os.environ["DATABASE_URL"],
                "LOG_LEVEL": "WARNING",
            }
            self.proc = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "app.main:app_factory", "--factory",
                 "--host", "127.0.0.1", "--port", str(self.port), "--log-level", "warning"],
                env=env,
            )
        self.wait_healthy()

    def kill9(self) -> None:
        if self.mode == "docker":
            subprocess.run(["docker", "compose", "kill", "-s", "KILL", "app"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            assert self.proc
            self.proc.send_signal(signal.SIGKILL)
            self.proc.wait()

    def wait_healthy(self, timeout: float = 90) -> None:
        end = time.time() + timeout
        while time.time() < end:
            try:
                if httpx.get(self.base_url + "/healthz", timeout=2).status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            time.sleep(0.3)
        raise SystemExit("server did not become healthy")

    def stop(self) -> None:
        if self.mode == "local" and self.proc and self.proc.poll() is None:
            self.proc.terminate()
            self.proc.wait(timeout=20)

    # -- inspection
    def peak_memory(self) -> str:
        try:
            if self.mode == "local":
                for line in Path(f"/proc/{self.proc.pid}/status").read_text().splitlines():
                    if line.startswith("VmHWM"):
                        return "peak RSS of the server process: " + line.split(":")[1].strip()
            else:
                out = subprocess.run(
                    ["docker", "compose", "exec", "-T", "app", "sh", "-c",
                     "cat /sys/fs/cgroup/memory.peak 2>/dev/null || cat /sys/fs/cgroup/memory/memory.max_usage_in_bytes"],
                    capture_output=True, text=True, check=True).stdout.strip()
                return f"container cgroup peak memory: {int(out) / MIB:.1f} MiB (limit 256 MiB)"
        except Exception as exc:  # noqa: BLE001 - informational only
            return f"unavailable ({exc})"
        return "unavailable"

    def disk_listing(self, sub: str) -> list[str]:
        if self.mode == "local":
            d = self.local_root / sub
            return sorted(p.name for p in d.iterdir()) if d.exists() else []
        out = subprocess.run(["docker", "compose", "exec", "-T", "app", "sh", "-c", f"ls -A /data/{sub}"],
                             capture_output=True, text=True).stdout
        return sorted(out.split())


def make_file(path: Path, size: int) -> str:
    h = hashlib.sha256()
    with open(path, "wb") as f:
        left = size
        while left:
            n = min(8 * MIB, left)
            b = os.urandom(n)
            h.update(b)
            f.write(b)
            left -= n
    return h.hexdigest()


def read_chunk(path: Path, n: int, cs: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(n * cs)
        return f.read(cs)


def put_chunk(client: httpx.Client, tid: str, path: Path, n: int, cs: int, retries: int = 1) -> bool:
    body = read_chunk(path, n, cs)
    digest = hashlib.sha256(body).hexdigest()
    for _ in range(retries):
        try:
            r = client.put(f"/transfers/{tid}/chunks/{n}", content=body, headers={"X-Chunk-SHA256": digest})
            if r.status_code == 200:
                return True
            if 400 <= r.status_code < 500:
                raise SystemExit(f"chunk {n} rejected: {r.status_code} {r.text}")
        except httpx.TransportError:
            time.sleep(0.5)
    return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["docker", "local"], default="docker")
    ap.add_argument("--base-url", default="http://127.0.0.1:8000")
    ap.add_argument("--size-mib", type=int, default=1024)
    ap.add_argument("--chunk-mib", type=int, default=8)
    ap.add_argument("--parallel", type=int, default=8)
    args = ap.parse_args()

    port = int(args.base_url.rsplit(":", 1)[1])
    server = Server(args.mode, args.base_url, port)
    size, cs = args.size_mib * MIB, args.chunk_mib * MIB
    total = -(-size // cs)
    tmp = Path(tempfile.mkdtemp(prefix="imdx-src-"))
    src = tmp / "payload.bin"
    client = httpx.Client(base_url=args.base_url, headers={"X-API-Key": KEY}, timeout=300,
                          limits=httpx.Limits(max_connections=32))
    try:
        step("0. start server")
        server.start()
        real(f"server up in mode={args.mode} at {args.base_url}")
        before = client.get("/tenants/me/usage").json()
        if before["available_bytes"] < size:
            raise SystemExit(f"tenant has only {before['available_bytes']} bytes free; run `make down` to reset")

        step(f"1. generate {args.size_mib} MiB random file")
        t0 = time.time()
        sha = make_file(src, size)
        real(f"generated {size} bytes in {time.time() - t0:.1f}s, sha256={sha}")

        step("2. start transfer + parallel upload")
        r = client.post("/transfers", json={"filename": "payload.bin", "size_bytes": size, "sha256": sha,
                                            "chunk_size": cs})
        r.raise_for_status()
        tid = r.json()["transfer_id"]
        real(f"transfer {tid}: {total} chunks of {args.chunk_mib} MiB, {args.parallel} parallel workers")

        order = list(range(total))
        random.shuffle(order)  # out-of-order on purpose
        done = 0
        lock = threading.Lock()

        def worker(n: int) -> None:
            nonlocal done
            if put_chunk(client, tid, src, n, cs):
                with lock:
                    done += 1

        kill_at = int(total * 0.4)
        ex = ThreadPoolExecutor(args.parallel)
        futures = [ex.submit(worker, n) for n in order]
        while done < kill_at:
            time.sleep(0.05)
        step(f"3. kill -9 the server now ({done}/{total} chunks acknowledged)")
        server.kill9()
        real("SIGKILL delivered (no graceful shutdown, no atexit, no flush)")
        for f in futures:
            f.result()
        ex.shutdown()
        real(f"workers stopped; {done} chunk PUTs had been acknowledged before the kill")

        step("4. restart and resume from server-reported state")
        server.start()
        st = client.get(f"/transfers/{tid}").json()
        real(f"after restart: received {st['received_chunks_count']}/{total}, ranges={st['received_ranges'][:120]}")
        if st["received_chunks_count"] < done:
            raise SystemExit("FAIL: server lost chunks that it had acknowledged")
        have = set(st["received_chunk_indices"])
        missing = [n for n in range(total) if n not in have]
        real(f"resending only the {len(missing)} missing chunks")
        with ThreadPoolExecutor(args.parallel) as ex2:
            results = list(ex2.map(lambda n: put_chunk(client, tid, src, n, cs, retries=5), missing))
        if not all(results):
            raise SystemExit("FAIL: could not upload all missing chunks")
        st = client.get(f"/transfers/{tid}").json()
        real(f"all chunks present: ranges={st['received_ranges']}")

        step("5. kill -9 DURING complete (1 GiB assembly in flight)")
        outcome: dict = {}

        def do_complete() -> None:
            try:
                outcome["r"] = client.post(f"/transfers/{tid}/complete")
            except httpx.TransportError as exc:
                outcome["err"] = exc

        th = threading.Thread(target=do_complete)
        th.start()
        time.sleep(1.0)
        server.kill9()
        th.join()
        if "r" in outcome and outcome["r"].status_code == 200:
            sim("complete finished before the kill landed (disk is fast); crash window not hit, see decisions.md")
            file_id = outcome["r"].json()["file_id"]
            server.start()
        else:
            real("complete request was cut off by SIGKILL")
            server.start()
            real(f"restart report: staging={server.disk_listing('staging')}, objects={server.disk_listing('objects')}")
            st = client.get(f"/transfers/{tid}").json()
            u = client.get("/tenants/me/usage").json()
            assert st["status"] == "uploading", st
            assert not server.disk_listing("objects"), "partial file visible!"
            assert u["reserved_bytes"] == size and u["used_bytes"] == before["used_bytes"], u
            leftovers = [n for n in server.disk_listing(f"staging/{tid}") if n.startswith(".assembling_")]
            assert not leftovers, leftovers
            real(f"consistent: status=uploading, no object visible, reserved={u['reserved_bytes']}, no .assembling_* left")
            step("6. complete again after the crash")
            t0 = time.time()
            r = client.post(f"/transfers/{tid}/complete")
            real(f"complete -> HTTP {r.status_code} in {time.time() - t0:.1f}s")
            r.raise_for_status()
            file_id = r.json()["file_id"]
        real(server.peak_memory())
        u = client.get("/tenants/me/usage").json()
        real(f"usage after complete: {u}")

        step("7. download + verify")
        h = hashlib.sha256()
        n_bytes = 0
        with client.stream("GET", f"/files/{file_id}") as resp:
            etag = resp.headers["etag"]
            for part in resp.iter_bytes(1 * MIB):
                h.update(part)
                n_bytes += len(part)
        real(f"downloaded {n_bytes} bytes, sha256={h.hexdigest()}")
        if h.hexdigest() != sha or n_bytes != size or etag != f'"{sha}"':
            raise SystemExit("FAIL: downloaded file differs from the uploaded file")
        real("OK: downloaded file is byte-identical (SHA-256 matches, ETag matches)")
        for rng, off, ln in [("bytes=0-99", 0, 100), (f"bytes={size - 500}-", size - 500, 500), ("bytes=-500", size - 500, 500)]:
            rr = client.get(f"/files/{file_id}", headers={"Range": rng})
            assert rr.status_code == 206 and rr.content == read_chunk_range(src, off, ln), rng
        real("OK: Range requests bytes=0-99, bytes=N-, bytes=-500 return exactly the right bytes (206)")
        link = client.post(f"/files/{file_id}/links", json={"ttl_seconds": 60}).json()
        anon = httpx.get(args.base_url + link["path"], headers={"Range": "bytes=0-9"})
        assert anon.status_code == 206 and anon.content == read_chunk_range(src, 0, 10)
        real("OK: signed link works without API key")

        step("SUMMARY")
        real("1 GiB upload, 8 parallel out-of-order chunks, 2x kill -9, resume, hash verified end to end")
        sim("'kill -9' is a SIGKILL to the process/container, not a power cut: the OS page cache survives, "
            "so fsync/directory-fsync behaviour is NOT exercised by this script")
        sim("traffic is one client on localhost; no network loss/latency was injected")
        if args.mode == "local":
            sim("local mode has NO 256 MB limit; only the peak RSS above is evidence of bounded memory "
                "(run `make load` for the real 256 MB cgroup limit)")
        else:
            real("app container ran with mem_limit 256m + memswap_limit 256m for the whole test")
        print("\nLOAD TEST PASSED")
    finally:
        client.close()
        shutil.rmtree(tmp, ignore_errors=True)
        server.stop()
        if args.mode == "local":
            shutil.rmtree(server.local_root, ignore_errors=True)


def read_chunk_range(path: Path, off: int, ln: int) -> bytes:
    with open(path, "rb") as f:
        f.seek(off)
        return f.read(ln)


if __name__ == "__main__":
    main()
