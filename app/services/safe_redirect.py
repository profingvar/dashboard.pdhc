"""Same-origin redirect targets only (DEBT-38).

`next=` values come from the query string or a form, so an attacker can put
anything there. Accept only a relative path on this origin: it must start with
a single "/", carry no scheme or host, and contain no backslash or control
character (browsers treat "/\\evil.example" and "/\\t/evil" like "//evil").
"""
from __future__ import annotations

from urllib.parse import urlsplit


def is_safe_next(target) -> bool:
    if not isinstance(target, str) or not target:
        return False
    if not target.startswith("/") or target.startswith("//"):
        return False
    if "\\" in target or any(ord(c) < 0x20 or ord(c) == 0x7F for c in target):
        return False
    parts = urlsplit(target)
    return not parts.scheme and not parts.netloc


def safe_next(target, default: str) -> str:
    """`target` when it is a same-origin relative path, else `default`."""
    return target if is_safe_next(target) else default
