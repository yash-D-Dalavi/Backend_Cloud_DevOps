"""Signed download links.

Token  =  base64url(payload) + "." + base64url(HMAC_SHA256(secret, payload))
payload = b"<link_id>|<file_id>|<tenant_id>|<exp_epoch>"

The signature covers all four fields. The DB row (``links``) is then consulted
for revocation and as the authority for expiry, so a link needs BOTH a valid
signature AND a live row. Every failure raises ``InvalidLink`` and the route
answers one generic 403 (no oracle telling an attacker which check failed).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import uuid
from dataclasses import dataclass


class InvalidLink(Exception):
    pass


@dataclass(frozen=True)
class LinkClaims:
    link_id: str
    file_id: str
    tenant_id: str
    exp_epoch: int


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _b64d(text: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))
    except Exception as exc:  # binascii.Error, ValueError
        raise InvalidLink("bad base64") from exc


def _sig(secret: str, payload: bytes) -> bytes:
    return hmac.new(secret.encode(), payload, hashlib.sha256).digest()


def sign(secret: str, claims: LinkClaims) -> str:
    payload = f"{claims.link_id}|{claims.file_id}|{claims.tenant_id}|{claims.exp_epoch}".encode()
    return f"{_b64e(payload)}.{_b64e(_sig(secret, payload))}"


def verify(secret: str, token: str) -> LinkClaims:
    """Check the signature (constant time) and parse the payload. Expiry/revocation are
    checked by the caller against the clock and the DB."""
    try:
        payload_b64, sig_b64 = token.split(".")
    except ValueError as exc:
        raise InvalidLink("malformed token") from exc
    payload = _b64d(payload_b64)
    given = _b64d(sig_b64)
    # compare_digest: runtime does not depend on how many leading bytes match.
    if not hmac.compare_digest(given, _sig(secret, payload)):
        raise InvalidLink("bad signature")
    try:
        link_id, file_id, tenant_id, exp = payload.decode().split("|")
        uuid.UUID(link_id)
        uuid.UUID(file_id)
        return LinkClaims(link_id, file_id, tenant_id, int(exp))
    except (ValueError, UnicodeDecodeError) as exc:
        raise InvalidLink("bad payload") from exc
