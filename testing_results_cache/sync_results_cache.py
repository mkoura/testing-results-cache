"""Helper functions for the sync-results table.

Like history_cache.py, this records which runs have a zip stored and when it
landed. A run is one network, one cardano-node version and one start time,
and a new upload for the same run replaces the old one instead of being
rejected as a duplicate. Each row points to the committed ZIP revision and
holds the summary facts read from it by sync_analyzer.py.
"""

import json
import logging
import sqlite3
import uuid
from datetime import UTC
from datetime import datetime
from typing import List
from typing import Optional

from testing_results_cache import common

LOGGER = logging.getLogger(__name__)

# See the comment on sync_results.timestamp in schema.sql - never rely on
# sqlite3's own datetime adapter/converter for this column. Same format as
# history_cache.py, for the same reason.
TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%S.%f"
ENTRY_COLUMNS = "id, environment, version, started, timestamp, facts, zip_revision"


def _format_timestamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime(TIMESTAMP_FORMAT)


def _parse_timestamp(value: str) -> datetime:
    return datetime.strptime(value, TIMESTAMP_FORMAT).replace(tzinfo=UTC)


def save_sync_results_entry(
    conn: sqlite3.Connection,
    environment: str,
    version: str,
    started: datetime,
    user_id: int,
    facts: Optional[dict],
) -> tuple[int, str, common.SyncResultsEntry | None]:
    """Stage an upload and return its run ID, file revision, and previous entry.

    The caller commits only after the new ZIP is in place. Take SQLite's write
    lock before reading the previous entry so two uploads cannot retire the same ZIP.
    """
    key = (environment, version, _format_timestamp(started))
    conn.execute("BEGIN IMMEDIATE")
    previous_row = conn.execute(
        f"SELECT {ENTRY_COLUMNS} FROM sync_results "
        "WHERE environment = ? AND version = ? AND started = ?",
        key,
    ).fetchone()
    previous = _entry(previous_row) if previous_row is not None else None
    revision = uuid.uuid4().hex
    cur = conn.execute(
        "INSERT INTO sync_results"
        "(environment, version, started, user_id, timestamp, facts, zip_revision) "
        "VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(environment, version, started) DO UPDATE SET "
        "user_id = excluded.user_id, timestamp = excluded.timestamp, facts = excluded.facts, "
        "zip_revision = excluded.zip_revision",
        (*key, user_id, _format_timestamp(datetime.now(UTC)), _facts_text(facts), revision),
    )
    cur.execute(
        "SELECT id FROM sync_results WHERE environment = ? AND version = ? AND started = ?",
        key,
    )
    run_id: int = cur.fetchone()[0]
    return run_id, revision, previous


def _facts_text(facts: Optional[dict]) -> Optional[str]:
    return None if facts is None else json.dumps(facts, separators=(",", ":"), allow_nan=False)


def save_facts(conn: sqlite3.Connection, entry: common.SyncResultsEntry, facts: dict) -> bool:
    """Store facts if the ZIP revision still matches. Does not commit."""
    cursor = conn.execute(
        "UPDATE sync_results SET facts = ? WHERE id = ? AND zip_revision IS ?",
        (_facts_text(facts), entry.id, entry.zip_revision),
    )
    return cursor.rowcount == 1


def _entry(row: tuple) -> Optional[common.SyncResultsEntry]:
    run_id, environment, version, started, timestamp, facts, zip_revision = row
    try:
        parsed_started = _parse_timestamp(started)
        parsed_timestamp = _parse_timestamp(timestamp)
    except ValueError:
        LOGGER.warning(f"Skipping malformed timestamps on sync-results row {run_id}")
        return None
    try:
        parsed_facts = None if facts is None else json.loads(facts)
    except ValueError:
        LOGGER.warning(f"Ignoring malformed facts on sync-results row {run_id}")
        parsed_facts = None
    return common.SyncResultsEntry(
        id=run_id,
        environment=environment,
        version=version,
        started=parsed_started,
        timestamp=parsed_timestamp,
        facts=parsed_facts,
        zip_revision=zip_revision,
    )


def get_sync_results(conn: sqlite3.Connection, run_id: int) -> Optional[common.SyncResultsEntry]:
    """Return the entry for one run, or None when there is no such run."""
    cur = conn.cursor()
    cur.execute(
        f"SELECT {ENTRY_COLUMNS} FROM sync_results WHERE id = ?",
        (run_id,),
    )
    row = cur.fetchone()
    return None if row is None else _entry(row)


def list_sync_results(conn: sqlite3.Connection) -> List[common.SyncResultsEntry]:
    """List every stored run, newest start first.

    A row with an unparseable timestamp is skipped rather than failing the
    whole listing - one corrupted row should not also hide every other
    run's entry from a caller who has nothing to do with it. It is still
    logged by id, so an operator doesn't need a table scan to find it.
    """
    cur = conn.cursor()
    cur.execute(f"SELECT {ENTRY_COLUMNS} FROM sync_results ORDER BY started DESC, id DESC")
    entries = [_entry(row) for row in cur.fetchall()]
    return [entry for entry in entries if entry is not None]
