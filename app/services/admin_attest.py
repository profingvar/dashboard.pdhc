"""Break-glass attestation kept in the session, with an expiry (DPIA B-10).

An SU admin's read outside their own care units is an admin OVERRIDE (#575,
re-homes #212). The operator attests a reason once via
``POST /admin-read-attest``; it is kept in the session so that the picker, the
charts and the EPS review queue do not ask again on every request.

Before B-10 that reason lived until the session ended, so one attestation
covered a whole working day. It now lives ``ADMIN_READ_REASON_TTL_SECONDS``
(default 1800 s, 30 minutes; env var or app config of the same name). The
expiry is stored as a UTC epoch timestamp next to the reason. A reason with no
timestamp, a malformed timestamp or a passed timestamp is not valid: both keys
are removed and the caller must attest again. A per-request
``X-Admin-Read-Reason`` header (API callers) is unaffected; it is read by the
charts gate and is never stored.
"""
from __future__ import annotations

import os
import time

from flask import current_app, session

REASON_KEY = "admin_read_reason"
EXPIRES_KEY = "admin_read_reason_expires_at"

#: Default lifetime of a session attestation, in seconds (30 minutes).
ADMIN_READ_REASON_TTL_SECONDS = 1800


def ttl_seconds() -> int:
    """App config wins over the env var; a bad or non-positive value falls
    back to the default rather than to "never expires"."""
    raw = None
    try:
        raw = current_app.config.get("ADMIN_READ_REASON_TTL_SECONDS")
    except RuntimeError:
        raw = None
    if raw is None:
        raw = os.environ.get("ADMIN_READ_REASON_TTL_SECONDS")
    try:
        val = int(raw) if raw is not None else ADMIN_READ_REASON_TTL_SECONDS
    except (TypeError, ValueError):
        return ADMIN_READ_REASON_TTL_SECONDS
    return val if val > 0 else ADMIN_READ_REASON_TTL_SECONDS


def remember(reason: str) -> float:
    """Store the attested reason and its UTC expiry. Returns the expiry."""
    expires_at = time.time() + ttl_seconds()
    session[REASON_KEY] = reason
    session[EXPIRES_KEY] = expires_at
    return expires_at


def forget() -> None:
    session.pop(REASON_KEY, None)
    session.pop(EXPIRES_KEY, None)


def session_reason() -> str:
    """The session's attested reason, or "" when there is none or it has
    expired. An expired (or undated) reason is removed from the session."""
    reason = (session.get(REASON_KEY) or "").strip()
    if not reason:
        if EXPIRES_KEY in session:
            forget()
        return ""
    try:
        expires_at = float(session.get(EXPIRES_KEY))
    except (TypeError, ValueError):
        forget()
        return ""
    if time.time() >= expires_at:
        forget()
        return ""
    return reason
