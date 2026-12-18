"""Requirement 7: tenant quota, atomic reservation under 20 simultaneous requests."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from helpers import MIB, make_blob, start
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

GIB = 1024**3


def test_usage_shape_and_seeded_quotas(a, b):
    ua, ub = a.get("/tenants/me/usage").json(), b.get("/tenants/me/usage").json()
    assert ua == {"tenant_id": "tenant-a", "name": "Tenant A", "quota_bytes": 2 * GIB,
                  "used_bytes": 0, "reserved_bytes": 0, "available_bytes": 2 * GIB}
    assert ub["quota_bytes"] == 5368709120 and ub["tenant_id"] == "tenant-b"


def _post(api, size):
    return api.post("/transfers", json={"filename": "f", "size_bytes": size, "sha256": "a" * 64, "chunk_size": 16 * MIB})


def test_twenty_simultaneous_reservations_exact(server, a):
    size = 300 * MIB  # 2 GiB / 300 MiB = 6.83 -> exactly 6 fit
    barrier = threading.Barrier(20)

    def go(_):
        barrier.wait()
        return _post(a, size).status_code

    with ThreadPoolExecutor(20) as ex:
        codes = list(ex.map(go, range(20)))
    assert codes.count(201) == 6 and codes.count(409) == 14, codes
    u = a.get("/tenants/me/usage").json()
    assert u["reserved_bytes"] == 6 * size and u["reserved_bytes"] <= u["quota_bytes"]
    with server.ctx.engine.connect() as c:
        assert c.execute(text("SELECT count(*) FROM transfers")).scalar() == 6


def test_quota_exceeded_409_body_and_no_side_effects(a):
    r = _post(a, 3 * GIB)
    assert r.status_code == 409 and r.json()["detail"]["error"] == "quota_exceeded"
    assert a.get("/tenants/me/usage").json()["reserved_bytes"] == 0
    assert _post(a, 2 * GIB).status_code == 201  # exactly the quota fits
    assert _post(a, 1).status_code == 409


def test_tenants_do_not_share_quota(a, b):
    assert _post(a, 2 * GIB).status_code == 201
    assert _post(b, 5 * GIB).status_code == 201
    assert _post(a, 1).status_code == 409 and _post(b, 1).status_code == 409


def test_quota_covers_used_plus_reserved(a):
    blob = make_blob(2 * MIB)
    tid = start(a, blob).json()["transfer_id"]
    assert a.get("/tenants/me/usage").json()["available_bytes"] == 2 * GIB - 2 * MIB
    assert a.delete(f"/transfers/{tid}").status_code == 204
    assert a.get("/tenants/me/usage").json()["available_bytes"] == 2 * GIB


def test_database_itself_refuses_over_allocation_and_negatives(server):
    """Even buggy code cannot corrupt quota: the CHECK constraints are the backstop."""
    with server.ctx.engine.connect() as c:
        with pytest.raises(IntegrityError):
            c.execute(text("UPDATE tenants SET reserved_bytes = quota_bytes + 1 WHERE id='tenant-a'"))
        c.rollback()
        with pytest.raises(IntegrityError):
            c.execute(text("UPDATE tenants SET reserved_bytes = -1 WHERE id='tenant-a'"))
        c.rollback()
