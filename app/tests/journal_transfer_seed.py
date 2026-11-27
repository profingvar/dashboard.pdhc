"""Synthetic journal rows for the transfer tests (#1064 step 4).

Pure SQLAlchemy Core over the Table objects it is given, importing nothing
from either app — so the SAME seed runs in dashboard.pdhc's tests and, by
path, inside record.pdhc's venv for the cross-repo round trip. Every row
satisfies the CHECKs of both schemas. No personnummer, no free text that
could be mistaken for one.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

PATIENT = "0b5c6a1e-6f43-4d6f-9a51-3a2f2b8e0001"
UNIT_A = "aaaaaaaa-0000-4000-8000-00000000000a"
DOCTOR = "11111111-1111-4111-8111-111111111111"
ENC = "e0000000-0000-4000-8000-000000000001"
OBS = "0b5e0000-0000-4000-8000-00000000000b"
EV_CREATE = "f0000000-0000-4000-8000-000000000001"
EV_SIGN = "f0000000-0000-4000-8000-000000000002"
EV_VIDIM = "f0000000-0000-4000-8000-000000000003"
TASK_DONE = "a0000000-0000-4000-8000-000000000001"
TASK_OPEN = "a0000000-0000-4000-8000-000000000002"

#: UTC with microseconds. NOT a +01:00 value: SQLite (the unit tests) stores a
#: tz-aware datetime by dropping the offset without converting, so 09:00+01:00
#: would read back as 09:00 UTC. Postgres timestamptz converts; the offset case
#: is tested there (test_journal_postgres_1064.py).
T0 = datetime(2026, 11, 25, 8, 0, 0, 123456, tzinfo=timezone.utc)


def _event(guid, activity, at, **over):
    d = {"guid": guid, "recorded_at": at, "activity": activity, "target_type": "Encounter",
         "target_id": ENC, "target_version": 1, "target_ref": f"Encounter/{ENC}/_history/1",
         "patient_guid": PATIENT, "encounter_guid": ENC, "agent_user_guid": DOCTOR,
         "agent_display": "Doktor Test", "agent_role": "doctor",
         "agent_hsa_id": "SE2321000016-SYN001", "agent_legitimation": "lakare",
         "unit_guid": UNIT_A, "unit_name": "Enhet A", "care_organisation_guid": None,
         "reason": None, "second_factor_method": None, "second_factor_verified_at": None,
         "session_id": "sid-1", "based_on_task_guid": None, "post_kind": None}
    d.update(over)
    return d


def rows() -> dict:
    events = [
        _event(EV_CREATE, "skapad", T0),
        _event(EV_SIGN, "signerad", T0 + timedelta(minutes=5), second_factor_method="passkey",
               second_factor_verified_at="2026-11-25T08:00:00Z"),
        _event(EV_VIDIM, "vidimerad", T0 + timedelta(minutes=9), target_type="Observation",
               target_id=OBS, target_ref=f"Observation/{OBS}/_history/1", encounter_guid=None,
               second_factor_method="totp", based_on_task_guid=TASK_DONE),
    ]
    task = {"authored_on": T0, "last_modified": T0, "status": "requested",
            "status_reason": None, "superseded_by_task_guid": None, "focus_id": OBS,
            "focus_version": 1, "focus_ref": f"Observation/{OBS}/_history/1",
            "observation_status": "final", "patient_guid": PATIENT,
            "owner_user_guid": DOCTOR, "owner_display": "Doktor Test", "unit_guid": UNIT_A,
            "service_request_guid": None, "feed_seq": 7,
            "snapshot": {"term": "P-Glukos", "value": 12.4, "unit": "mmol/L", "å": "ä"},
            "priority": "urgent", "limit_state": "judged",
            "limit_basis": {"status": "above", "low": 3.0, "high": 10.0},
            "limit_checked_at": T0, "completed_at": None, "completed_by_user_guid": None,
            "completed_by_display": None, "vidimering_event_guid": None}
    done = dict(task, guid=TASK_DONE, status="completed",
                completed_at=T0 + timedelta(minutes=9), completed_by_user_guid=DOCTOR,
                completed_by_display="Doktor Test", vidimering_event_guid=EV_VIDIM,
                last_modified=T0 + timedelta(minutes=9))
    open_ = dict(task, guid=TASK_OPEN, focus_version=2,
                 focus_ref=f"Observation/{OBS}/_history/2", feed_seq=8, limit_state="pending",
                 limit_basis=None, limit_checked_at=None)
    cursor = [{"feed": "cdr1", "seq": 8, "initialised_as": "from_start",
               "updated_at": T0 + timedelta(minutes=10)}]
    return {"journal_provenance": events, "journal_task": [done, open_],
            "vidimering_cursor": cursor}


def seed(conn, tables: dict) -> dict:
    """Insert rows() into `tables` ({name: Table}) on `conn`. Returns the rows."""
    r = rows()
    for name in ("journal_provenance", "journal_task", "vidimering_cursor"):
        for row in r[name]:
            conn.execute(tables[name].insert().values(**row))
    return r
