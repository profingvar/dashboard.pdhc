"""#1019 (epic #1015): ips.pdhc was renamed eps.pdhc.

Every read of a patient-registry environment variable goes through
`eps_env`. Phase 4 (#1028, 2026-12-04) REMOVED the deprecated `IPS_*`
fallback: ips' per-caller counter showed no service on the old name since
2026-11-21, and every running container carries a filled `EPS_*` twin.

`eps_env("BASE_URL")` is `EPS_BASE_URL` as set (a blank value reads as
blank, i.e. "not configured"), else `default` -- whatever the call site
passed. An `IPS_*` variable is NEVER read. No default is invented (#833).
"""
from __future__ import annotations

import os
from typing import Optional


def eps_env(suffix: str, default: Optional[str] = "") -> Optional[str]:
    value = os.environ.get("EPS_" + suffix)
    return default if value is None else value
