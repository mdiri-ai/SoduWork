"""Authenticated bookmarks for a single version of an account's notice feed."""

import base64
import binascii
import hashlib
import hmac
import struct
from datetime import datetime, timedelta, timezone

from fastapi import HTTPException

from ..config import get_settings

# 16 bytes for generation and timestamp, up to 1024 for the UTF-8 identity,
# and a 32-byte signature fit in 1433 base64url characters including the prefix.
MAX_LENGTH = 1536
_PREFIX = "v1."
_HEADER = struct.Struct(">Qq")
_MAC_SIZE = hashlib.sha256().digest_size
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def expired():
    return HTTPException(409, {
        "code": "account_notice_cursor_expired",
        "message": "Notification page changed; refresh the inbox",
    })


def _sign(owner, epoch, payload):
    scope = b"account-notice-cursor/v1\0" + epoch.encode("ascii") + b"\0" + owner.encode("utf-8") + b"\0"
    return hmac.digest(get_settings().auth_secret.encode("utf-8"), scope + payload, "sha256")


def _base64url(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def encode(owner, epoch, generation, at, identity):
    utc = at.replace(tzinfo=timezone.utc) if at.tzinfo is None else at.astimezone(timezone.utc)
    delta = utc - _EPOCH
    micros = ((delta.days * 86400 + delta.seconds) * 1_000_000) + delta.microseconds
    payload = _HEADER.pack(generation, micros) + identity.encode("utf-8")
    return _PREFIX + _base64url(payload + _sign(owner, epoch, payload))


def decode(owner, epoch, token):
    if not token.startswith(_PREFIX):
        raise expired()
    try:
        encoded = token[len(_PREFIX):]
        if len(token) > MAX_LENGTH:
            raise ValueError
        raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
        if len(raw) <= _HEADER.size + _MAC_SIZE or _base64url(raw) != encoded:
            raise ValueError
        payload, actual_mac = raw[:-_MAC_SIZE], raw[-_MAC_SIZE:]
        if not hmac.compare_digest(actual_mac, _sign(owner, epoch, payload)):
            raise ValueError
        generation, micros = _HEADER.unpack(payload[:_HEADER.size])
        identity = payload[_HEADER.size:].decode("utf-8")
        if len(identity) > 256:
            raise ValueError
        return generation, _EPOCH + timedelta(microseconds=micros), identity
    except (ValueError, binascii.Error, OverflowError) as error:
        raise HTTPException(400, "Invalid notification cursor") from error
