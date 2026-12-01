"""The public sync analyzer: run facts, chart series and zip downloads.

The analyzer page lives in the cardano-node-tests docs site. It reads
`sync_analyzer.json` from the dashboard folder for the list of stored runs
and their numbers, draws graphs from `/sync-analyzer/runs/<id>/series.json`,
and links to `/sync-analyzer/runs/<id>/zip`. The routes are public, and the
web server must forward `/sync-analyzer/*` to the service.
"""

import fcntl
import functools
import hashlib
import json
import math
import os
import pathlib as pl
import re
import sqlite3
import statistics
import typing as tp
import zipfile
from datetime import UTC
from datetime import datetime

import click
import flask

from testing_results_cache import common
from testing_results_cache import flask_db
from testing_results_cache import sync_results_cache
from testing_results_cache import sync_series

SCHEMA = 1
SERIES_SCHEMA = 1
MAX_SERIES_MEMBER_BYTES = 32 * 1024**2
MAX_CACHED_SERIES = 8
INDEX_FILE = "sync_analyzer.json"
LOCK_FILE = ".sync_analyzer.lock"
RESULTS_MEMBER = "node_sync_results.json"
MAX_PICK = 4
# An epoch is slow when it took this long and this many times its neighbours.
SLOW_EPOCH_SECONDS = 600
SLOW_EPOCH_RATIO = 2
NEIGHBOURS = 3
# RSS "at the end" is the median of this many final samples, not the last one.
END_SAMPLES = 200
CPU_PERCENTILE = 0.95
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHORT_COMMIT = 8

analyzer = flask.Blueprint("sync_analyzer", __name__)


def results_file(run_id: int) -> pl.Path:
    """Return where the zip of a run is stored."""
    folder = pl.Path(flask.current_app.config["SYNC_RESULTS_FOLDER"])
    return folder / f"{run_id}.zip"


def label(version: str) -> str:
    """Return the display label, shortening full commit hashes."""
    return version[:SHORT_COMMIT] if COMMIT_RE.match(version) else version


def _cli_version(raw: tp.Optional[str]) -> tp.Optional[str]:
    """Return the version number from a `cardano-cli x.y.z - ...` string."""
    if not raw:
        return None
    return raw.split(" - ", 1)[0].removeprefix("cardano-cli ").strip()


def _slow_epochs(epochs: tp.Dict[int, float]) -> tp.List[dict]:
    """Return the epochs that took far longer than the epochs around them."""
    ordered = sorted(epochs)
    slow = []
    for pos, epoch in enumerate(ordered):
        around = ordered[max(0, pos - NEIGHBOURS) : pos] + ordered[pos + 1 : pos + 1 + NEIGHBOURS]
        if not around:
            continue
        typical = statistics.median(epochs[other] for other in around)
        seconds = epochs[epoch]
        if seconds > SLOW_EPOCH_SECONDS and seconds > SLOW_EPOCH_RATIO * typical:
            slow.append({"epoch": epoch, "seconds": seconds, "neighbours": typical})
    return slow


def _percentile(values: tp.List[float], fraction: float) -> tp.Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(len(ordered) * fraction))]


def facts_from_results(doc: dict) -> dict:
    """Return the numbers the analyzer shows for one node sync results document.

    Args:
        doc: The parsed `node_sync_results.json`.

    Returns:
        The facts, with None for every number the document does not have.
    """
    log_values = doc.get("log_values") or {}
    samples = [value for _, value in sorted(log_values.items()) if isinstance(value, dict)]
    rss = [float(value["rss_ram"]) for value in samples if value.get("rss_ram")]
    cpu = [float(value["cpu"]) for value in samples if value.get("cpu") is not None]
    epochs = {
        int(epoch): float(seconds)
        for epoch, seconds in (doc.get("sync_duration_per_epoch") or {}).items()
    }
    eras = {
        era: {
            "seconds": doc.get(f"{era}_sync_duration_secs"),
            "slots_per_second": doc.get(f"{era}_sync_speed_sps"),
        }
        for era in sync_series.ERAS
        if doc.get(f"{era}_sync_duration_secs") is not None
    }
    return {
        "node": doc.get("tag_no1"),
        "cli": _cli_version(doc.get("cli_version1")),
        "started": doc.get("start_sync_time1"),
        "ended": doc.get("end_sync_time1"),
        "seconds": doc.get("sync_time_seconds1"),
        "last_slot": doc.get("last_slot_no1"),
        "last_epoch": max(epochs) if epochs else None,
        "epochs": len(epochs),
        "chain_bytes": doc.get("chain_size_bytes"),
        "cores": doc.get("no_of_cpu_cores"),
        "ram_gb": doc.get("total_ram_in_GB"),
        "kernel": doc.get("platform_release"),
        "eras": eras,
        "rss_peak_bytes": max(rss) if rss else None,
        "rss_end_bytes": statistics.median(rss[-END_SAMPLES:]) if rss else None,
        "cpu_median": statistics.median(cpu) if cpu else None,
        "cpu_p95": _percentile(cpu, CPU_PERCENTILE),
        "slow_epochs": _slow_epochs(epochs),
    }


def read_facts(zip_path: pl.Path) -> tp.Optional[dict]:
    """Return the facts of the node results file inside a stored zip.

    Args:
        zip_path: The stored zip.

    Returns:
        The facts, or None when the zip has no readable node results file.
    """
    with zipfile.ZipFile(zip_path) as zf:
        if RESULTS_MEMBER not in zf.namelist():
            flask.current_app.logger.info(
                f"{zip_path.name} holds no {RESULTS_MEMBER}; no facts for the analyzer"
            )
            return None
        try:
            doc = json.loads(zf.read(RESULTS_MEMBER))
        except ValueError:
            flask.current_app.logger.warning(
                f"{RESULTS_MEMBER} in {zip_path.name} is not valid JSON"
            )
            return None
    if not isinstance(doc, dict):
        flask.current_app.logger.warning(
            f"{RESULTS_MEMBER} in {zip_path.name} is not a JSON object"
        )
        return None
    return facts_from_results(doc)


def build_index(conn: sqlite3.Connection) -> dict:
    """Build the analyzer's run list from the database.

    Args:
        conn: An open database connection.

    Returns:
        The document the analyzer page reads: every stored run, newest
        start first, with its facts and the size of its zip.
    """
    runs = []
    for entry in sync_results_cache.list_sync_results(conn):
        path = results_file(entry.id)
        runs.append(
            {
                "id": entry.id,
                "environment": entry.environment,
                "version": entry.version,
                "label": label(entry.version),
                "started": entry.started.isoformat(),
                "uploaded": entry.timestamp.isoformat(),
                "zip_bytes": path.stat().st_size if path.is_file() else None,
                "facts": entry.facts,
            }
        )
    return {
        "schema": SCHEMA,
        "generated_at": datetime.now(UTC).isoformat(),
        "max_pick": MAX_PICK,
        "runs": runs,
    }


def rebuild_index(conn: sqlite3.Connection, folder: pl.Path) -> None:
    """Rebuild the index file, one rebuild at a time.

    Args:
        conn: An open database connection.
        folder: The dashboard folder.
    """
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / LOCK_FILE).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        common.replace_json(folder / INDEX_FILE, build_index(conn))


def rebuild_index_for_app(conn: sqlite3.Connection) -> bool:
    """Rebuild the index file using the app's configuration.

    Args:
        conn: An open database connection.

    Returns:
        False when no DASHBOARD_FOLDER is configured, so nothing was done.
    """
    configured = flask.current_app.config.get("DASHBOARD_FOLDER")
    if not configured:
        return False
    rebuild_index(conn, pl.Path(configured))
    return True


def facts_for_upload(zip_path: pl.Path) -> tp.Optional[dict]:
    """Return the facts of a zip about to be stored, or None when they cannot be read.

    Args:
        zip_path: The validated upload, not yet renamed into place.
    """
    try:
        facts = read_facts(zip_path)
    except Exception:
        flask.current_app.logger.exception(f"Failed to read the facts of {zip_path.name}")
        return None
    if facts is not None and not _finite(facts):
        flask.current_app.logger.warning(f"{RESULTS_MEMBER} in {zip_path.name} holds inf or NaN")
        return None
    return facts


def _finite(value: object) -> bool:
    """Return whether a document holds only numbers JSON can carry."""
    if isinstance(value, float):
        return math.isfinite(value)
    if isinstance(value, dict):
        return all(_finite(v) for v in value.values())
    if isinstance(value, list):
        return all(_finite(v) for v in value)
    return True


def after_upload(conn: sqlite3.Connection) -> None:
    """Rewrite the index after an upload.

    The upload is already stored and answered, so a failure here is logged
    and does not change the upload's outcome.

    Args:
        conn: The connection the upload was stored with.
    """
    try:
        rebuild_index_for_app(conn)
    except Exception:
        flask.current_app.logger.exception("Failed to rebuild the sync analyzer index")


def _read_entry(run_id: int) -> common.SyncResultsEntry | None:
    try:
        return sync_results_cache.get_sync_results(flask_db.get_db(), run_id)
    except sqlite3.Error:
        flask.current_app.logger.exception(f"Failed to read sync results ({run_id})")
        common.abort_json(500, "Failed to read sync results")


def _zip_identity(stat: os.stat_result) -> tuple[int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _series_busy() -> tp.NoReturn:
    common.abort_json(503, "This run is being replaced; try again shortly", {"Retry-After": "1"})


@functools.lru_cache(maxsize=MAX_CACHED_SERIES)
def _series_response_data(
    path: pl.Path, run_id: int, uploaded: str, identity: tuple[int, int, int, int]
) -> tuple[bytes, str]:
    """Read and encode one upload once per worker while it stays in the cache."""
    with path.open("rb") as stream, zipfile.ZipFile(stream) as archive:
        if _zip_identity(os.fstat(stream.fileno())) != identity:
            _series_busy()
        try:
            member = archive.getinfo(RESULTS_MEMBER)
        except KeyError:
            common.abort_json(404, f"Run {run_id} has no {RESULTS_MEMBER}")
        if member.file_size > MAX_SERIES_MEMBER_BYTES:
            common.abort_json(422, f"Run {run_id} has too much data to chart")
        doc = json.loads(archive.read(member))
    if not isinstance(doc, dict):
        common.abort_json(422, f"Run {run_id} has invalid chart data")
    series = sync_series.from_results(doc)
    if not any(
        series[key]
        for key in ("progress", "heap_by_slot", "cpu_by_slot", "epoch_seconds", "era_seconds")
    ):
        common.abort_json(422, f"Run {run_id} has no usable chart data")
    body = json.dumps(
        {"schema": SERIES_SCHEMA, "run_id": run_id, "uploaded": uploaded, **series},
        separators=(",", ":"),
        allow_nan=False,
    ).encode()
    return body, hashlib.sha256(body).hexdigest()


@analyzer.route("/sync-analyzer/runs/<int:run_id>/series.json", methods=["GET"])
def get_run_series(run_id: int) -> flask.Response:
    """Send chart series from the run's current upload, with conditional caching."""
    entry = _read_entry(run_id)
    if entry is None:
        common.abort_json(404, f"No sync results found for run {run_id}")
    path = results_file(run_id)
    previous = path.with_suffix(".zip.prev")
    uploaded = entry.timestamp.isoformat()
    try:
        if previous.exists():
            _series_busy()
        identity = _zip_identity(path.stat())
        body, etag = _series_response_data(path, run_id, uploaded, identity)
        # Uploads swap the zip before committing its revision to SQLite.
        if previous.exists() or _zip_identity(path.stat()) != identity:
            _series_busy()
        current = _read_entry(run_id)
        if current is None or current.timestamp != entry.timestamp:
            _series_busy()
    except FileNotFoundError:
        if previous.exists():
            _series_busy()
        common.abort_json(404, f"No sync results found for run {run_id}")
    except (ValueError, RecursionError, zipfile.BadZipFile):
        common.abort_json(422, f"Run {run_id} has invalid chart data")
    except OSError:
        flask.current_app.logger.exception(f"Failed to read chart data for sync run {run_id}")
        common.abort_json(500, "Failed to read chart data")

    response = flask.Response(body, mimetype="application/json")
    response.set_etag(etag)
    response.cache_control.public = True
    response.cache_control.no_cache = True
    response.make_conditional(flask.request)
    return response


def send_zip(run_id: int) -> flask.Response:
    """Send the stored zip of a run, or abort with 404 when there is none."""
    entry = _read_entry(run_id)
    if entry is None:
        common.abort_json(404, "No sync results found for this run")

    filepath = results_file(run_id)
    if not filepath.is_file():
        # DB says yes, disk says no - usually server-side data loss, not a
        # client error, so log it loudly; the 404 alone would hide the
        # distinction from the operator. There is one narrow, self-healing
        # exception: an overwrite in upload_sync_results moves the old file
        # to <name>.prev, then renames the new one into place - a request
        # landing in that microsecond gap sees a real but transient miss,
        # not data loss. Check for a matching .prev file before treating
        # this log line as an incident.
        flask.current_app.logger.error(
            f"Sync-results DB row exists for run {run_id} but file {filepath} is missing"
        )
        common.abort_json(404, "No sync results found for this run")

    response = flask.send_file(filepath, mimetype="application/zip")
    response.headers["Content-Disposition"] = (
        f'attachment; filename="sync_results-{entry.environment}-{entry.version}.zip"'
    )
    return response


@analyzer.route("/sync-analyzer/runs/<int:run_id>/zip", methods=["GET"])
def get_run_zip(run_id: int) -> flask.Response:
    """Download the stored zip of a run, for visitors of the analyzer page."""
    return send_zip(run_id)


@click.command("build-sync-analyzer")
@click.option(
    "--refresh-facts",
    is_flag=True,
    help="Read the facts of every stored run from its zip again first.",
)
def build_sync_analyzer_command(refresh_facts: bool) -> None:
    """Rebuild the sync analyzer index in DASHBOARD_FOLDER."""
    configured = flask.current_app.config.get("DASHBOARD_FOLDER")
    if not configured:
        msg = "DASHBOARD_FOLDER is not set in the instance config."
        raise click.ClickException(msg)
    conn = flask_db.get_db()
    if refresh_facts:
        for entry in sync_results_cache.list_sync_results(conn):
            path = results_file(entry.id)
            if not path.is_file():
                click.echo(f"Run {entry.id} has no zip on disk; facts left as they are.")
                continue
            facts = facts_for_upload(path)
            if facts is None:
                click.echo(f"Run {entry.id}: no readable facts in its zip; left as they are.")
                continue
            sync_results_cache.save_facts(conn, entry.id, facts)
            conn.commit()
    rebuild_index(conn, pl.Path(configured))
    click.echo(f"Sync analyzer data written to {configured}.")
