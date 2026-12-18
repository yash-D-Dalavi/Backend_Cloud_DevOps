"""Requirements 5 and 6: Range downloads, ETag/If-Range, signed links."""

from __future__ import annotations

import hmac as hmac_module
from datetime import timedelta

import pytest
from helpers import MIB, finished_file, make_blob

from app import clock, links
from app.http_range import RangeNotSatisfiable, if_range_allows_partial, parse_range


# ------------------------------------------------------------ range parser unit
@pytest.mark.parametrize(
    "header,total,expected",
    [
        ("bytes=0-99", 1000, (0, 99)),
        ("bytes=500-", 1000, (500, 999)),
        ("bytes=-500", 1000, (500, 999)),
        ("bytes=-5000", 1000, (0, 999)),  # suffix longer than file -> whole file
        ("bytes=990-5000", 1000, (990, 999)),  # end clamped
        ("bytes=0-0", 1000, (0, 0)),
        ("BYTES=0-9", 1000, (0, 9)),
    ],
)
def test_parse_range_ok(header, total, expected):
    assert parse_range(header, total) == expected


@pytest.mark.parametrize(
    "header",
    ["bytes=1000-", "bytes=1000-1100", "bytes=5-2", "bytes=-0", "bytes=-", "bytes=abc", "bytes=0-1,5-6",
     "items=0-5", "0-5", "bytes=1-2-3", "bytes=--5", ""],
)
def test_parse_range_bad(header):
    with pytest.raises(RangeNotSatisfiable):
        parse_range(header, 1000)


def test_if_range_logic():
    assert if_range_allows_partial(None, '"x"')
    assert if_range_allows_partial('"x"', '"x"')
    assert not if_range_allows_partial('"y"', '"x"')
    assert not if_range_allows_partial('W/"x"', '"x"')
    assert not if_range_allows_partial("Wed, 21 Oct 2026 07:28:00 GMT", '"x"')


# ------------------------------------------------------------ HTTP range e2e
@pytest.fixture
def stored(a):
    file_id, blob = finished_file(a, make_blob(2 * MIB + 1000, seed=9))
    return file_id, blob.data, blob.sha


def test_full_download_headers(a, stored):
    fid, data, digest = stored
    r = a.get(f"/files/{fid}")
    assert r.status_code == 200 and r.content == data
    assert r.headers["accept-ranges"] == "bytes"
    assert r.headers["etag"] == f'"{digest}"'
    assert r.headers["content-length"] == str(len(data))


@pytest.mark.parametrize(
    "rng,lo,hi",
    [("bytes=0-99", 0, 99), ("bytes=500-", 500, None), ("bytes=-500", -500, None), ("bytes=10-10", 10, 10)],
)
def test_range_206(a, stored, rng, lo, hi):
    fid, data, _ = stored
    r = a.get(f"/files/{fid}", headers={"Range": rng})
    assert r.status_code == 206
    start = lo if lo >= 0 else len(data) + lo
    end = (hi if hi is not None else len(data) - 1)
    assert r.content == data[start : end + 1]
    assert r.headers["content-range"] == f"bytes {start}-{end}/{len(data)}"
    assert r.headers["content-length"] == str(end - start + 1)
    assert r.headers["accept-ranges"] == "bytes"


def test_range_across_chunk_boundary(a, stored):
    fid, data, _ = stored
    r = a.get(f"/files/{fid}", headers={"Range": f"bytes={MIB - 10}-{MIB + 10}"})
    assert r.status_code == 206 and r.content == data[MIB - 10 : MIB + 11]


@pytest.mark.parametrize("rng", ["bytes=999999999-", "bytes=5-2", "bytes=abc", "bytes=-0", "bytes=0-1,3-4", "pages=1-2"])
def test_range_416(a, stored, rng):
    fid, data, _ = stored
    r = a.get(f"/files/{fid}", headers={"Range": rng})
    assert r.status_code == 416
    assert r.headers["content-range"] == f"bytes */{len(data)}"


def test_if_range(a, stored):
    fid, data, digest = stored
    etag = f'"{digest}"'
    ok = a.get(f"/files/{fid}", headers={"Range": "bytes=0-9", "If-Range": etag})
    assert ok.status_code == 206 and ok.content == data[:10]
    stale = a.get(f"/files/{fid}", headers={"Range": "bytes=0-9", "If-Range": '"deadbeef"'})
    assert stale.status_code == 200 and stale.content == data  # whole file, not a fragment
    date = a.get(f"/files/{fid}", headers={"Range": "bytes=0-9", "If-Range": "Wed, 21 Oct 2026 07:28:00 GMT"})
    assert date.status_code == 200


# ------------------------------------------------------------------ links
def _link(a, fid, ttl=None):
    r = a.post(f"/files/{fid}/links", json={} if ttl is None else {"ttl_seconds": ttl})
    assert r.status_code == 201, r.text
    return r.json()


def test_link_download_without_key_and_default_ttl(anon, a, stored):
    fid, data, digest = stored
    j = _link(a, fid)
    assert j["url"].endswith(f"/d/{j['token']}") and j["link_id"]
    r = anon.get(f"/d/{j['token']}")
    assert r.status_code == 200 and r.content == data
    assert r.headers["etag"] == f'"{digest}"'
    r = anon.get(f"/d/{j['token']}", headers={"Range": "bytes=-100"})
    assert r.status_code == 206 and r.content == data[-100:]
    assert anon.get(f"/d/{j['token']}", headers={"Range": "bytes=9999999-"}).status_code == 416
    r = anon.get(f"/d/{j['token']}", headers={"Range": "bytes=0-4", "If-Range": '"nope"'})
    assert r.status_code == 200
    from datetime import datetime

    ttl = (datetime.fromisoformat(j["expires_at"]) - clock.utcnow()).total_seconds()
    assert 880 < ttl <= 900


@pytest.mark.parametrize("ttl", [0, -1, 3601, 99999, "abc", 1.5])
def test_ttl_out_of_range_422(a, stored, ttl):
    assert a.post(f"/files/{stored[0]}/links", json={"ttl_seconds": ttl}).status_code == 422


def test_ttl_bounds_ok(a, stored):
    assert _link(a, stored[0], 1)
    assert _link(a, stored[0], 3600)


def test_tampered_tokens_403(anon, a, stored):
    tok = _link(a, stored[0])["token"]
    payload, sig = tok.split(".")
    flipped_sig = sig[:-2] + ("AA" if sig[-2:] != "AA" else "BB")
    flipped_payload = ("A" if payload[0] != "A" else "B") + payload[1:]
    for bad in [f"{payload}.{flipped_sig}", f"{flipped_payload}.{sig}", payload, f"{payload}.", "garbage", f"{payload}.{sig}.x", "a.b"]:
        assert anon.get(f"/d/{bad}").status_code == 403, bad


def test_token_cannot_be_repointed_to_another_file(anon, a, stored):
    """Re-signing with a wrong secret / editing file_id must fail: signature covers file_id."""
    fid, _, _ = stored
    other, _ = finished_file(a, make_blob(2 * MIB, seed=33))
    tok = _link(a, fid)["token"]
    payload, sig = tok.split(".")
    raw = links._b64d(payload).decode().split("|")
    raw[1] = other
    forged = links._b64e("|".join(raw).encode()) + "." + sig  # keep the OLD signature
    assert anon.get(f"/d/{forged}").status_code == 403
    claims = links.LinkClaims(raw[0], other, raw[2], int(raw[3]))
    wrong_secret = links.sign("some-other-secret-0123456789", claims)
    assert anon.get(f"/d/{wrong_secret}").status_code == 403


def test_expiry_403(anon, a, stored, monkeypatch):
    j = _link(a, stored[0], 60)
    assert anon.get(f"/d/{j['token']}").status_code == 200
    real = clock.utcnow
    monkeypatch.setattr(clock, "utcnow", lambda: real() + timedelta(seconds=61))
    assert anon.get(f"/d/{j['token']}").status_code == 403


def test_expiry_real_clock(anon, a, stored):
    import time

    j = _link(a, stored[0], 1)
    assert anon.get(f"/d/{j['token']}").status_code == 200
    time.sleep(2.1)
    assert anon.get(f"/d/{j['token']}").status_code == 403


def test_revocation_immediate_both_routes(anon, a, b, stored):
    fid, _, _ = stored
    j1, j2 = _link(a, fid), _link(a, fid)
    assert anon.get(f"/d/{j1['token']}").status_code == 200
    assert b.delete(f"/links/{j1['link_id']}").status_code == 404  # other tenant cannot revoke
    assert a.delete(f"/files/{fid}/links/{j1['link_id']}").status_code == 204
    assert anon.get(f"/d/{j1['token']}").status_code == 403  # immediately
    assert anon.get(f"/d/{j2['token']}").status_code == 200  # others unaffected
    assert a.delete(f"/links/{j2['link_id']}").status_code == 204
    assert anon.get(f"/d/{j2['token']}").status_code == 403
    assert a.delete(f"/links/{j2['link_id']}").status_code == 204  # idempotent
    assert a.delete(f"/files/{fid}/links/nonexistent").status_code == 404


def test_signature_compared_in_constant_time(monkeypatch):
    seen = []
    real = hmac_module.compare_digest

    def spy(x, y):
        seen.append((x, y))
        return real(x, y)

    monkeypatch.setattr(links.hmac, "compare_digest", spy)
    claims = links.LinkClaims("11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222", "tenant-a", 4102444800)
    tok = links.sign("s" * 20, claims)
    assert links.verify("s" * 20, tok) == claims
    assert len(seen) == 1
