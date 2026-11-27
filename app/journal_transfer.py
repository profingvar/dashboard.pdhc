"""Moving the journal's three tables between record.pdhc and dashboard.pdhc (#1064 step 4).

BYTE-IDENTICAL in record.pdhc/app/journal_transfer.py and
dashboard.pdhc/app/journal_transfer.py — a copy per repo, no shared library
code (the session_headers.py convention). A test in each repo pins this file's
sha256, so the two copies cannot drift apart unnoticed. Change it in one repo,
copy it to the other, update both pins.

Pure SQLAlchemy Core: it imports nothing from either app. The caller passes a
Connection and the Table objects, so the same code reads in record and writes
in dashboard, and works in the other direction too (B11: emergency way back).

THE FILE (JSON Lines, written 600 by the exporting CLI):
  line 1   header {schema, source_service, generated_at,
                   tables: {name: {pk, count, digest}}}
  line 2.. {"table": name, "row": {column: wire value}}   one per row

CANONICAL FORM (what the digest is taken over, R4):
  datetime  UTC, ISO 8601 with microseconds, "Z" (a naive value is UTC)
  JSON      json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)
  other     as is (str, int, bool, None)
  a row     the same json.dumps over {column: canonical value}
  digest    sha256 over the canonical rows sorted by primary key, each
            followed by "\\n"; the empty table has the digest of nothing

IMPORT RULES (`import_rows`), all inside the caller's ONE transaction:
  * every column is inserted EXPLICITLY, so a server/ORM default can never
    replace recorded_at, authored_on or a guid;
  * order journal_provenance, journal_task, vidimering_cursor;
  * a primary key that already exists with an IDENTICAL canonical row is
    skipped; one that exists with ANY difference aborts everything;
  * afterwards the digest is recomputed FROM THE DATABASE and must equal the
    file's, so a row already in the target that the file lacks aborts too.
INSERT fires neither the append-only trigger nor the task guard (they guard
UPDATE, DELETE and TRUNCATE), so the CHECK constraints are the only rules
tried — and they hold, because the rows passed the same rules at the source.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import JSON, DateTime, select

SCHEMA = "pdhc.journal-transfer/1"
#: (table, primary key) in import order
TABLES = (("journal_provenance", "guid"), ("journal_task", "guid"),
          ("vidimering_cursor", "feed"))
TABLE_NAMES = tuple(t for t, _pk in TABLES)
PK = dict(TABLES)


class TransferError(Exception):
    pass


# ---------------------------------------------------------------- canonical form

def _utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def canonical_value(value):
    if isinstance(value, datetime):
        return _utc(value).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return value


def canonical_row(table: str, row) -> str:
    """One row (a mapping of column -> value) in canonical text. `table` is
    part of the signature so a caller cannot mix rows of two tables silently."""
    if table not in PK:
        raise TransferError(f"unknown table {table!r}")
    return json.dumps({k: canonical_value(v) for k, v in dict(row).items()},
                      sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest_rows(table: str, rows) -> str:
    pk = PK[table]
    h = hashlib.sha256()
    for r in sorted((dict(r) for r in rows), key=lambda r: str(r[pk])):
        h.update(canonical_row(table, r).encode("utf-8") + b"\n")
    return h.hexdigest()


# ---------------------------------------------------------------- wire form

def to_wire(value):
    """A value as it is written to the file: datetimes as canonical text,
    JSON as JSON (not as a string), the rest as is."""
    if isinstance(value, datetime):
        return canonical_value(value)
    return value


def _is_datetime(col) -> bool:
    return isinstance(col.type, DateTime)


def _is_json(col) -> bool:
    return isinstance(col.type, JSON)


def from_wire(table_obj, row: dict) -> dict:
    """A file row -> the values to INSERT, typed by the TARGET table. Refuses
    a row whose columns are not exactly the table's."""
    cols = {c.name: c for c in table_obj.columns}
    if set(row) != set(cols):
        missing, extra = sorted(set(cols) - set(row)), sorted(set(row) - set(cols))
        raise TransferError(f"{table_obj.name}: columns differ from the table "
                            f"(missing {missing}, unknown {extra})")
    out = {}
    for name, value in row.items():
        col = cols[name]
        if value is not None and _is_datetime(col):
            if not isinstance(value, str):
                raise TransferError(f"{table_obj.name}.{name}: a time must be text")
            value = _utc(datetime.fromisoformat(value.replace("Z", "+00:00")))
        elif value is not None and _is_json(col) and isinstance(value, str):
            raise TransferError(f"{table_obj.name}.{name}: JSON column given as text")
        out[name] = value
    return out


# ---------------------------------------------------------------- read side

def read_table(conn, table_obj) -> list[dict]:
    pk = PK[table_obj.name]
    rows = conn.execute(select(table_obj).order_by(table_obj.c[pk])).mappings().all()
    return [dict(r) for r in rows]


def table_digests(conn, tables: dict) -> dict:
    """{name: {count, digest}} read from the database."""
    out = {}
    for name in TABLE_NAMES:
        rows = read_table(conn, tables[name])
        out[name] = {"count": len(rows), "digest": digest_rows(name, rows)}
    return out


def export_lines(conn, tables: dict, *, source_service: str, generated_at: str) -> list[str]:
    """The whole file as lines (no trailing newlines). Reads only."""
    header = {"schema": SCHEMA, "source_service": source_service,
              "generated_at": generated_at, "tables": {}}
    body = []
    for name in TABLE_NAMES:
        rows = read_table(conn, tables[name])
        header["tables"][name] = {"pk": PK[name], "count": len(rows),
                                  "digest": digest_rows(name, rows)}
        for r in rows:
            body.append(json.dumps({"table": name,
                                    "row": {k: to_wire(v) for k, v in r.items()}},
                                   sort_keys=True, ensure_ascii=False))
    return [json.dumps(header, sort_keys=True, ensure_ascii=False)] + body


# ---------------------------------------------------------------- the file

def parse_lines(lines, tables: dict) -> tuple[dict, dict]:
    """(header, {name: [typed rows]}), after checking the schema, every
    table's count and the digest of the FILE's rows against its header."""
    lines = [ln for ln in (x.strip() for x in lines) if ln]
    if not lines:
        raise TransferError("empty file")
    try:
        header = json.loads(lines[0])
    except ValueError:
        raise TransferError("line 1 is not JSON")
    if not isinstance(header, dict) or header.get("schema") != SCHEMA:
        raise TransferError(f"not a {SCHEMA} file")
    hdr_tables = header.get("tables") or {}
    if set(hdr_tables) != set(TABLE_NAMES):
        raise TransferError(f"the header must name exactly {list(TABLE_NAMES)}")
    rows: dict = {n: [] for n in TABLE_NAMES}
    for i, ln in enumerate(lines[1:], start=2):
        try:
            rec = json.loads(ln)
        except ValueError:
            raise TransferError(f"line {i} is not JSON")
        name = rec.get("table") if isinstance(rec, dict) else None
        if name not in rows or not isinstance(rec.get("row"), dict):
            raise TransferError(f"line {i}: unknown table or no row")
        rows[name].append(from_wire(tables[name], rec["row"]))
    for name in TABLE_NAMES:
        want = hdr_tables[name]
        if want.get("count") != len(rows[name]):
            raise TransferError(f"{name}: header says {want.get('count')} rows, "
                                f"the file holds {len(rows[name])}")
        got = digest_rows(name, rows[name])
        if want.get("digest") != got:
            raise TransferError(f"{name}: the file's rows do not match the header digest "
                                f"({got[:12]} != {str(want.get('digest'))[:12]})")
        pks = [str(r[PK[name]]) for r in rows[name]]
        if len(set(pks)) != len(pks):
            raise TransferError(f"{name}: a primary key appears twice")
    return header, rows


def parse_expect(raw: str) -> tuple[int, int, int]:
    try:
        parts = tuple(int(x) for x in str(raw).split(","))
    except ValueError:
        raise TransferError("--expect takes three integers P,T,C")
    if len(parts) != 3 or any(p < 0 for p in parts):
        raise TransferError("--expect takes three integers P,T,C")
    return parts


def check_expect(header: dict, expect: tuple[int, int, int]) -> None:
    got = tuple(header["tables"][n]["count"] for n in TABLE_NAMES)
    if got != tuple(expect):
        raise TransferError(f"--expect {','.join(map(str, expect))} but the file holds "
                            f"{','.join(map(str, got))}; nothing imported")


# ---------------------------------------------------------------- write side

def import_rows(conn, tables: dict, header: dict, rows: dict) -> dict:
    """Insert in the caller's transaction. Returns {name: {inserted, skipped}}.
    Raises TransferError (the caller rolls back) on any difference."""
    result = {}
    for name in TABLE_NAMES:
        t = tables[name]
        pk = PK[name]
        ins = skip = 0
        for r in rows[name]:
            existing = conn.execute(select(t).where(t.c[pk] == r[pk])).mappings().first()
            if existing is not None:
                if canonical_row(name, dict(existing)) != canonical_row(name, r):
                    raise TransferError(f"{name} {r[pk]} already exists with other content; "
                                        "nothing imported")
                skip += 1
                continue
            conn.execute(t.insert().values(**r))
            ins += 1
        result[name] = {"inserted": ins, "skipped": skip}
    db_side = table_digests(conn, tables)
    for name in TABLE_NAMES:
        want = header["tables"][name]
        if db_side[name]["count"] != want["count"] or db_side[name]["digest"] != want["digest"]:
            raise TransferError(
                f"{name}: after import the database holds {db_side[name]['count']} rows, "
                f"digest {db_side[name]['digest'][:12]}; the file says {want['count']}, "
                f"{str(want['digest'])[:12]}. Nothing imported.")
    return result
