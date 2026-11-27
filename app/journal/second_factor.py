"""D4: signing is a logged-in act WITH A SECOND FACTOR (plan §4.3).

The SSO blob carries, for a professional (as for a patient, #1040):

    second_factor: {enrolled: bool, verified: bool, method: str, verified_at: ...}

`enrolled` is about the account, `verified` about THIS token: the person
logged in with the factor. Only `verified is True` passes — a truthy string,
a missing key or a missing object all refuse, because an absent field must
never read as consent to sign (sso is adding the field for professionals; a
blob from before that change has none, and refuses).

Pure: blob in, answer out. tests/test_journal.py tables it and mutates it.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

#: Actions that require the second factor (D4). Creating a post does not:
#: an unsigned post is a draft until someone signs it.
#: #1056 (operator 2026-11-25): vidimering too — every act except creation.
REQUIRED_FOR = frozenset({"signerad", "kontrasignerad", "rattad", "makulerad",
                          "felregistrerad", "vidimerad"})

MSG_NOT_ENROLLED = (
    "Signering, kontrasignering, vidimering, rättelse och makulering kräver inloggning med andra "
    "faktor (D4). Ditt konto har ingen andra faktor registrerad. Registrera en "
    "(passkey eller engångskod) i SSO, logga ut och logga sedan in igen med den.")
MSG_NOT_VERIFIED = (
    "Signering, kontrasignering, vidimering, rättelse och makulering kräver inloggning med andra "
    "faktor (D4). Den här inloggningen gjordes utan andra faktor. Logga ut och logga in "
    "igen med din andra faktor – den är registrerad i SSO.")
MSG_UNKNOWN = (
    "Signering, kontrasignering, vidimering, rättelse och makulering kräver inloggning med andra "
    "faktor (D4), men SSO uppgav inte om inloggningen gjordes med andra faktor. Logga ut "
    "och logga in igen med din andra faktor (den registreras i SSO).")


@dataclass(frozen=True)
class SecondFactor:
    ok: bool
    method: Optional[str] = None
    verified_at: Optional[str] = None
    message: str = ""


def check(blob: Optional[dict]) -> SecondFactor:
    sf = (blob or {}).get("second_factor")
    if not isinstance(sf, dict):
        return SecondFactor(False, message=MSG_UNKNOWN)
    if sf.get("verified") is not True:
        return SecondFactor(False, message=(
            MSG_NOT_ENROLLED if sf.get("enrolled") is False else MSG_NOT_VERIFIED))
    method = str(sf.get("method") or "").strip()[:32]
    if not method:
        # Verified but unnamed: the Provenance row must say HOW (DB CHECK).
        return SecondFactor(False, message=MSG_UNKNOWN)
    at = sf.get("verified_at")
    return SecondFactor(True, method=method, verified_at=None if at is None else str(at)[:64])
