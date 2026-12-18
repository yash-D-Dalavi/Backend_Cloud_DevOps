"""Requirement 0: X-API-Key auth and tenant isolation."""

from __future__ import annotations

import pytest
from helpers import MIB, finished_file, make_blob, put, start
from sqlalchemy import text

from app.seed import seed_tenants


def test_health_and_ui_are_public(anon):
    assert anon.get("/healthz").json() == {"status": "ok"}
    r = anon.get("/ui")
    assert r.status_code == 200 and "IMDX test console" in r.text


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/tenants/me/usage"),
        ("POST", "/transfers"),
        ("GET", "/transfers/x"),
        ("PUT", "/transfers/x/chunks/0"),
        ("POST", "/transfers/x/complete"),
        ("GET", "/files/x"),
        ("POST", "/files/x/links"),
        ("DELETE", "/links/x"),
    ],
)
def test_missing_key_is_401(anon, method, path):
    assert anon.request(method, path).status_code == 401


def test_wrong_key_is_401(server):
    from conftest import Api

    api = Api(server.base_url, "not-a-real-key")
    assert api.get("/tenants/me/usage").status_code == 401


def test_cross_tenant_ids_are_404_everywhere(a, b):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    file_id, _ = finished_file(a)

    assert b.get(f"/transfers/{tid}").status_code == 404
    assert put(b, tid, 0, blob.chunk(0)).status_code == 404
    assert b.post(f"/transfers/{tid}/complete").status_code == 404
    assert b.delete(f"/transfers/{tid}").status_code == 404
    assert b.get(f"/files/{file_id}").status_code == 404
    assert b.get(f"/files/{file_id}/info").status_code == 404
    assert b.post(f"/files/{file_id}/links", json={}).status_code == 404
    # and the owner is unaffected
    assert a.get(f"/transfers/{tid}").status_code == 200
    assert a.get(f"/files/{file_id}").status_code == 200


def test_404_body_identical_for_missing_and_foreign(a, b):
    tid = start(a, make_blob(2 * MIB)).json()["transfer_id"]
    foreign = b.get(f"/transfers/{tid}")
    missing = b.get("/transfers/00000000-0000-0000-0000-000000000000")
    assert foreign.status_code == missing.status_code == 404
    assert foreign.json() == missing.json()


def test_tenant_field_in_body(a):
    blob = make_blob(2 * MIB)
    assert start(a, blob, tenant="tenant-a").status_code == 201
    assert start(a, blob, tenant="Tenant A").status_code == 201  # name also accepted
    r = start(a, blob, tenant="tenant-b")
    assert r.status_code == 404  # documented decision: naming another tenant -> 404


def test_seed_is_idempotent_and_keeps_usage(server, a):
    a.post("/transfers", json={"filename": "x", "size_bytes": 5 * MIB, "sha256": "0" * 64, "chunk_size": MIB})
    before = a.get("/tenants/me/usage").json()
    seed_tenants(server.ctx)
    seed_tenants(server.ctx)
    assert a.get("/tenants/me/usage").json() == before
    with server.ctx.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM tenants")).scalar() == 2
        quotas = dict(c.execute(text("SELECT id, quota_bytes FROM tenants")).all())
    assert quotas == {"tenant-a": 2147483648, "tenant-b": 5368709120}
