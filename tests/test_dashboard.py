"""Tests for the public dashboard data (dashboard.py) and its upload hook."""

import copy
import fcntl
import http
import json
import pathlib as pl
import threading
import time
import typing as tp
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import click
import flask
import flask.testing
import pytest
from click.testing import CliRunner
from click.testing import Result

from testing_results_cache import dashboard
from testing_results_cache import flask_db

NOW = datetime.now(UTC)

BASE: dict = {
    "schema": 1,
    "project": "cardano-node-tests",
    "testrun_name": "nightly",
    "run_id": "1",
    "step": "main",
    "origin": "ci",
    "timestamp": NOW.isoformat(),
    "duration": 10.0,
    "exit_code": 0,
    "filtered": False,
    "counts": {"total": 100, "passed": 90, "failed": 0, "broken": 0, "skipped": 10},
    "quality": {"never_run": 0, "no_history_id": 0, "read_errors": 0},
    "versions": {"cardano_node": "10.5.0", "cardano_cli": None, "db_sync": None},
    "commands": {"count": 1000, "coverage_pct": 30.0},
}

SYNC_BASE: dict = {
    "schema": 1,
    "project": "cardano-sync-tests",
    "testrun_name": "sync-node-mainnet",
    "run_id": "40689480314",
    "step": "main",
    "origin": "ci",
    "timestamp": NOW.isoformat(),
    "duration": 132111.0,
    "exit_code": 0,
    "counts": {"total": 4, "passed": 4, "failed": 0, "broken": 0, "skipped": 0},
    "quality": {"never_run": 0},
    "versions": {"cardano_node": "11.2.0", "cardano_cli": "11.6.0.0", "cardano_db_sync": None},
    "sync": {"env": "mainnet", "kind": "node", "cpu_cores": 32, "ram_gb": 134},
}

# Every key a document may carry. Anything else reaching the file is a leak.
TOP_KEYS = {
    "schema",
    "generated_at",
    "window_days",
    "all_time",
    "test_runs",
    "daily",
    "latest",
    "releases",
    "sync",
}
SYNC_RUN_KEYS = {"started", "kind", "network", "source", "seconds", "completed", "node", "db_sync"}
TEST_RUN_KEYS = {
    "name",
    "source",
    "type",
    "release",
    "runs",
    "tests",
    "seconds",
    "invocations",
    "submits",
    "first",
    "last",
}
DAILY_KEYS = {"date", "name", "source", "runs", "tests", "seconds", "invocations", "submits"}
LATEST_KEYS = {"started", "name", "source", "steps", "tests", "seconds", "node", "db_sync"}
RELEASE_KEYS = {"name", "version", "runs", "tests", "last"}
UPGRADE_STEPS = 3
OLD_DAYS = dashboard.WINDOW_DAYS + 5
WAITING_TESTS = 7
HOOK_TESTS = 33
TWO_RUNS = 2
SKIP_TOTAL = 100
CLI_A = 1000
CLI_B = 250
SUBMITS_A = 40
SUBMITS_B = 7
SKIP_SKIPPED = 25


def _doc(**overrides: object) -> dict:
    """Return an upload document with the given top-level fields replaced."""
    out = copy.deepcopy(BASE)
    out.update(overrides)
    return out


def _sync_doc(**overrides: object) -> dict:
    """Return a sync run upload document with the given top-level fields replaced."""
    out = copy.deepcopy(SYNC_BASE)
    out.update(overrides)
    return out


def _counts(total: int) -> dict:
    """Return a count block whose buckets fit the total."""
    return {"total": total, "passed": total, "failed": 0, "broken": 0, "skipped": 0}


def _upload(client: flask.testing.FlaskClient, headers: dict, doc: dict) -> None:
    """Upload a document through the real route and require it to be stored."""
    response = client.put("/stats", data=json.dumps(doc), headers=headers)
    assert response.status_code == http.HTTPStatus.OK, response.data


def _ago(days: float) -> str:
    """Return an ISO-8601 timestamp the given number of days before NOW."""
    return (NOW - timedelta(days=days)).isoformat()


def _run(app: flask.Flask, command: click.Command) -> Result:
    """Invoke a click command inside the app context it expects."""
    with app.app_context():
        return CliRunner().invoke(command, [], obj=app)


def _build(app: flask.Flask) -> dict:
    """Build the dashboard document from the test database."""
    with app.app_context():
        return dashboard.build(flask_db.get_db(), now=NOW)


@pytest.fixture
def seeded(client: flask.testing.FlaskClient, auth_headers: dict) -> dict:
    """Store a known mix of runs and return the expected totals, computed here."""
    runs = [
        _doc(run_id="1", timestamp=_ago(2), counts=_counts(100), duration=10.0),
        _doc(run_id="2", timestamp=_ago(1), counts=_counts(120), duration=12.0),
        _doc(run_id="3", timestamp=_ago(OLD_DAYS), counts=_counts(80), duration=8.0),
        _doc(
            testrun_name="node-1050",
            run_id="50",
            timestamp=_ago(1),
            counts=_counts(200),
            duration=20.0,
            release=True,
            versions={"cardano_node": "10.5.0"},
        ),
        _doc(
            testrun_name="nightly", run_id="99", origin="local", counts=_counts(999), release=True
        ),
    ]
    for doc in runs:
        _upload(client, auth_headers, doc)
    # One upgrade run: three steps under one run id, node version changing.
    for i, (cases, node) in enumerate(((10, "10.4.0"), (20, "10.4.0"), (30, "10.5.0")), start=1):
        _upload(
            client,
            auth_headers,
            _doc(
                testrun_name="nightly-upgrade",
                run_id="7",
                step=f"step{i}",
                timestamp=_ago(1 - i / 100),
                counts=_counts(cases),
                duration=float(cases),
                versions={"cardano_node": node},
            ),
        )
    ci_tests = 100 + 120 + 80 + 200 + 10 + 20 + 30
    return {
        "ci_runs": 3 + 1 + 1,
        "ci_tests": ci_tests,
        "local_runs": 1,
        "local_tests": 999,
        "all_time_runs": 3 + 1 + 1 + 1,
        "all_time_tests": ci_tests + 999,
        "window_nightly_runs": 2,
        "window_nightly_tests": 220,
        "upgrade_tests": 60,
    }


class TestBuild:
    """Tests for the numbers and shape of the dashboard document."""

    def test_all_time_totals_count_ci_and_local_runs(self, app: flask.Flask, seeded: dict) -> None:
        """Count every run ever stored, split by source."""
        totals = _build(app)["all_time"]
        assert totals["runs"] == seeded["all_time_runs"]
        assert totals["tests"] == seeded["all_time_tests"]
        assert totals["by_source"]["ci"]["runs"] == seeded["ci_runs"]
        assert totals["by_source"]["ci"]["tests"] == seeded["ci_tests"]
        assert totals["by_source"]["local"]["runs"] == seeded["local_runs"]
        assert totals["by_source"]["local"]["tests"] == seeded["local_tests"]

    def test_a_local_run_is_kept_apart_from_ci(self, app: flask.Flask, seeded: dict) -> None:
        """Keep a local release run under its own source."""
        assert seeded
        doc = _build(app)
        local = [t for t in doc["test_runs"] if t["source"] == "local"]
        assert [(t["name"], t["runs"], t["release"]) for t in local] == [("nightly", 1, True)]
        assert {r["source"] for r in doc["latest"]} == {"ci", "local"}

    def test_an_unknown_origin_is_shown_as_local(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Never let an origin other than ci or local reach the page."""
        _upload(client, auth_headers, _doc(origin="staging-box-7"))
        doc = _build(app)
        assert "staging-box-7" not in json.dumps(doc)
        assert {t["source"] for t in doc["test_runs"]} == {"local"}

    def test_an_upgrade_counts_as_one_run(self, app: flask.Flask, seeded: dict) -> None:
        """Sum the three steps of an upgrade into one run."""
        doc = _build(app)
        upgrade = next(t for t in doc["test_runs"] if t["name"] == "nightly-upgrade")
        assert upgrade["type"] == "upgrade"
        assert upgrade["runs"] == 1
        assert upgrade["tests"] == seeded["upgrade_tests"]
        latest = next(r for r in doc["latest"] if r["name"] == "nightly-upgrade")
        assert latest["steps"] == UPGRADE_STEPS
        assert latest["tests"] == seeded["upgrade_tests"]

    def test_the_last_step_gives_the_node_version(self, app: flask.Flask, seeded: dict) -> None:
        """Report the version of the upgrade's final step."""
        assert seeded
        latest = next(r for r in _build(app)["latest"] if r["name"] == "nightly-upgrade")
        assert latest["node"] == "10.5.0"

    def test_daily_entries_cover_the_window_only(self, app: flask.Flask, seeded: dict) -> None:
        """Leave a run older than the window out of the daily totals."""
        doc = _build(app)
        nightly = [d for d in doc["daily"] if d["name"] == "nightly" and d["source"] == "ci"]
        assert sum(d["runs"] for d in nightly) == seeded["window_nightly_runs"]
        assert sum(d["tests"] for d in nightly) == seeded["window_nightly_tests"]

    def test_the_window_includes_recent_runs(self, app: flask.Flask, seeded: dict) -> None:
        """Include every recent CI run in the latest runs."""
        assert seeded
        names = {r["name"] for r in _build(app)["latest"]}
        assert names == {"nightly", "node-1050", "nightly-upgrade"}

    def test_ci_and_local_releases_are_listed_with_versions(
        self, app: flask.Flask, seeded: dict
    ) -> None:
        """List both CI and local runs uploaded with release true under releases tested."""
        assert seeded
        doc = _build(app)
        assert doc["releases"] == [
            {
                "name": "nightly",
                "version": "10.5.0",
                "runs": 1,
                "tests": 999,
                "last": NOW.isoformat(),
            },
            {
                "name": "node-1050",
                "version": "10.5.0",
                "runs": 1,
                "tests": 200,
                "last": _ago(1),
            },
        ]
        flags = {(t["name"], t["source"]): t["release"] for t in doc["test_runs"]}
        assert flags == {
            ("nightly", "ci"): False,
            ("nightly", "local"): True,
            ("node-1050", "ci"): True,
            ("nightly-upgrade", "ci"): False,
        }

    def test_only_allowed_fields_appear(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Never copy anything from the stored document beyond the listed fields."""
        marker = "NOT-FOR-THE-PUBLIC"
        _upload(
            client,
            auth_headers,
            _doc(
                notes=marker,
                quality={"never_run": 0, "no_history_id": 0, "read_errors": 0, "x": marker},
            ),
        )
        _upload(client, auth_headers, _sync_doc(notes=marker, sync={"host": marker}))
        doc = _build(app)
        assert marker not in json.dumps(doc)
        assert set(doc) == TOP_KEYS
        assert all(set(t) == TEST_RUN_KEYS for t in doc["test_runs"])
        assert all(set(d) == DAILY_KEYS for d in doc["daily"])
        assert all(set(r) == LATEST_KEYS for r in doc["latest"])
        assert all(set(r) == RELEASE_KEYS for r in doc["releases"])
        assert set(doc["sync"]) == {"runs"}
        assert all(set(r) == SYNC_RUN_KEYS for r in doc["sync"]["runs"])

    def test_sync_runs_are_their_own_test_types(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Count a sync run with the others, typed node-sync or db-sync, timed by its sync."""
        _upload(client, auth_headers, _doc(counts=_counts(100), duration=10.0))
        _upload(client, auth_headers, _sync_doc())
        _upload(
            client,
            auth_headers,
            _sync_doc(
                testrun_name="sync-dbsync-preview",
                run_id="2",
                duration=14852.0,
                counts={"total": 9, "passed": 8, "failed": 0, "broken": 0, "skipped": 1},
                versions={"cardano_node": "11.1.1", "cardano_db_sync": "13.7.2.1"},
            ),
        )
        doc = _build(app)
        assert doc["all_time"]["runs"] == 1 + 1 + 1
        assert doc["all_time"]["tests"] == 100 + 4 + 8
        assert doc["all_time"]["seconds"] == 10.0 + 132111.0 + 14852.0
        assert {(t["name"], t["type"]) for t in doc["test_runs"]} == {
            ("nightly", "regression"),
            ("sync-node-mainnet", "node-sync"),
            ("sync-dbsync-preview", "db-sync"),
        }
        assert sorted((r["name"], r["node"], r["db_sync"]) for r in doc["latest"]) == [
            ("nightly", "10.5.0", None),
            ("sync-dbsync-preview", "11.1.1", "13.7.2.1"),
            ("sync-node-mainnet", "11.2.0", None),
        ]

    def test_sync_runs_in_the_window_carry_their_detail(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """List the window's sync runs newest first with network, versions and completion."""
        _upload(client, auth_headers, _sync_doc(run_id="1", timestamp=_ago(2), duration=132111.0))
        _upload(
            client,
            auth_headers,
            _sync_doc(
                run_id="2",
                testrun_name="sync-dbsync-preview",
                timestamp=_ago(1),
                duration=14852.0,
                exit_code=1,
                versions={"cardano_node": "11.1.1", "cardano_db_sync": "13.7.2.1"},
            ),
        )
        _upload(
            client, auth_headers, _sync_doc(run_id="3", timestamp=_ago(OLD_DAYS), duration=116618.0)
        )
        runs = _build(app)["sync"]["runs"]
        assert [
            (r["kind"], r["network"], r["node"], r["db_sync"], r["seconds"], r["completed"])
            for r in runs
        ] == [
            ("dbsync", "preview", "11.1.1", "13.7.2.1", 14852.0, False),
            ("node", "mainnet", "11.2.0", None, 132111.0, True),
        ]

    def test_a_broken_stored_document_is_tolerated(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Still count a run whose stored document cannot be read."""
        _upload(client, auth_headers, _doc(release=True))
        with app.app_context():
            conn = flask_db.get_db()
            conn.execute("UPDATE testrun_stats SET payload = 'not json'")
            conn.commit()
        doc = _build(app)
        assert doc["all_time"]["runs"] == 1
        assert doc["latest"][0]["node"] is None
        assert doc["releases"] == []

    def test_a_ci_and_a_local_run_with_one_id_are_two_runs(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Keep a CI run and a local run apart even when they share a run id."""
        _upload(client, auth_headers, _doc(run_id="7", origin="ci", release=True))
        _upload(client, auth_headers, _doc(run_id="7", origin="local", release=True))
        _upload(
            client, auth_headers, _doc(run_id="7", origin="local", step="upgrade", release=True)
        )
        doc = _build(app)
        assert doc["all_time"]["runs"] == TWO_RUNS
        assert sorted(r["source"] for r in doc["latest"]) == ["ci", "local"]
        assert [r["runs"] for r in doc["releases"]] == [TWO_RUNS]

    def test_latest_runs_come_newest_first(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """List the most recent run first."""
        for run_id, days in (("old", 3), ("new", 1), ("mid", 2)):
            _upload(client, auth_headers, _doc(run_id=run_id, timestamp=_ago(days)))
        started = [r["started"] for r in _build(app)["latest"]]
        assert started == sorted(started, reverse=True)

    def test_a_nested_release_key_is_not_a_release(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Count only a top-level release flag, not one buried in another field."""
        _upload(client, auth_headers, _doc(notes={"release": True}))
        doc = _build(app)
        assert doc["releases"] == []
        assert [t["release"] for t in doc["test_runs"]] == [False]

    def test_an_unusable_version_is_dropped(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Drop a version that is not a short string rather than publish it."""
        _upload(client, auth_headers, _doc(versions={"cardano_node": "x" * 500}))
        assert _build(app)["latest"][0]["node"] is None

    def test_skipped_tests_are_not_counted(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Count only the tests that ran, in every total the page shows."""
        counts = {
            "total": SKIP_TOTAL,
            "passed": SKIP_TOTAL - SKIP_SKIPPED,
            "failed": 0,
            "broken": 0,
            "skipped": SKIP_SKIPPED,
        }
        _upload(client, auth_headers, _doc(counts=counts, release=True))
        doc = _build(app)
        ran = SKIP_TOTAL - SKIP_SKIPPED
        assert doc["all_time"]["tests"] == ran
        assert [d["tests"] for d in doc["daily"]] == [ran]
        assert [r["tests"] for r in doc["latest"]] == [ran]
        assert [r["tests"] for r in doc["releases"]] == [ran]

    def test_cli_counts_are_summed(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Add up CLI invocations and submits per day, per testrun and all time."""
        for run_id, count, submits in (("1", CLI_A, SUBMITS_A), ("2", CLI_B, SUBMITS_B)):
            _upload(
                client,
                auth_headers,
                _doc(run_id=run_id, commands={"count": count, "submits": submits}),
            )
        doc = _build(app)
        assert doc["all_time"]["invocations"] == CLI_A + CLI_B
        assert doc["all_time"]["submits"] == SUBMITS_A + SUBMITS_B
        (nightly,) = doc["test_runs"]
        assert (nightly["invocations"], nightly["submits"]) == (
            CLI_A + CLI_B,
            SUBMITS_A + SUBMITS_B,
        )
        assert [(d["invocations"], d["submits"]) for d in doc["daily"]] == [
            (CLI_A + CLI_B, SUBMITS_A + SUBMITS_B)
        ]

    def test_cli_counts_add_up_across_upgrade_steps(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        """Sum the CLI counts of every step of one upgrade run."""
        for i in range(1, UPGRADE_STEPS + 1):
            _upload(
                client,
                auth_headers,
                _doc(
                    testrun_name="nightly-upgrade",
                    run_id="9",
                    step=f"step{i}",
                    timestamp=_ago(0.5 - i / 100),
                    commands={"count": CLI_B, "submits": SUBMITS_B},
                ),
            )
        (day,) = _build(app)["daily"]
        assert day["runs"] == 1
        assert (day["invocations"], day["submits"]) == (
            UPGRADE_STEPS * CLI_B,
            UPGRADE_STEPS * SUBMITS_B,
        )

    @pytest.mark.parametrize("bad", [-1, True, "1000", 10**12, None])
    def test_an_implausible_cli_count_is_ignored(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict, bad: object
    ) -> None:
        """Count a value that is not a plausible non-negative integer as zero."""
        _upload(client, auth_headers, _doc(commands={"count": bad, "submits": bad}))
        totals = _build(app)["all_time"]
        assert (totals["invocations"], totals["submits"]) == (0, 0)

    def test_an_empty_database_builds_an_empty_document(self, app: flask.Flask) -> None:
        """Build a valid document before any run is stored."""
        doc = _build(app)
        zero = {"runs": 0, "tests": 0, "seconds": 0, "invocations": 0, "submits": 0}
        assert doc["all_time"] == {**zero, "by_source": {"ci": zero, "local": zero}}
        assert doc["daily"] == doc["latest"] == doc["releases"] == []


class TestWrite:
    """Tests for writing and replacing the dashboard file."""

    @pytest.mark.parametrize(
        ("stored_version", "published_version"),
        [
            ("cardano-db-sync 13.9.0.0 - linux-x86_64 - ghc-9.6", "13.9.0.0"),
            (
                "cardano-db-sync 13.9.0.0-rc.1+build.12345 - linux-x86_64 - ghc-9.6",
                "13.9.0.0-rc.1+build.12345",
            ),
            ("13.9.0.0-rc.1", "13.9.0.0-rc.1"),
            (None, None),
        ],
    )
    def test_rebuild_publishes_short_db_sync_versions(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
        stored_version: tp.Optional[str],
        published_version: tp.Optional[str],
    ) -> None:
        """Shorten the version from a previously stored run without changing its payload."""
        _upload(
            client,
            auth_headers,
            _sync_doc(
                testrun_name="sync-dbsync-preview",
                timestamp=_ago(7),
                versions={"cardano_node": "11.2.3", "cardano_db_sync": stored_version},
            ),
        )
        with app.app_context():
            conn = flask_db.get_db()
            (payload,) = conn.execute("SELECT payload FROM testrun_stats").fetchone()
            assert json.loads(payload)["versions"]["cardano_db_sync"] == stored_version
            dashboard.rebuild(conn, tmp_path)
            (payload_after_rebuild,) = conn.execute("SELECT payload FROM testrun_stats").fetchone()
            assert payload_after_rebuild == payload

        written = json.loads((tmp_path / dashboard.DATA_FILE).read_text())
        (latest,) = written["latest"]
        assert (latest["node"], latest["db_sync"]) == ("11.2.3", published_version)

    def test_rebuild_writes_the_file(
        self, app: flask.Flask, seeded: dict, tmp_path: pl.Path
    ) -> None:
        """Write a document that matches a fresh build."""
        with app.app_context():
            dashboard.rebuild(flask_db.get_db(), tmp_path)
        written = json.loads((tmp_path / dashboard.DATA_FILE).read_text())
        assert written["all_time"]["tests"] == seeded["all_time_tests"]
        assert list(tmp_path.glob(".*.tmp")) == []

    @pytest.mark.parametrize("days", [1, OLD_DAYS])
    def test_an_overflowing_duration_keeps_the_old_file(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
        days: int,
    ) -> None:
        """Keep the old file rather than publish a duration that is not finite."""
        for run_id in ("a", "b"):
            _upload(client, auth_headers, _doc(run_id=run_id, timestamp=_ago(days)))
        data_file = tmp_path / dashboard.DATA_FILE
        with app.app_context():
            conn = flask_db.get_db()
            dashboard.rebuild(conn, tmp_path)
            old = data_file.read_bytes()
            # The API refuses such durations, so write them outside it.
            conn.execute("UPDATE testrun_stats SET duration = 1e308")
            conn.commit()

            with pytest.raises(ValueError, match="Out of range float"):
                dashboard.rebuild(conn, tmp_path)

        assert data_file.read_bytes() == old
        assert list(tmp_path.glob(".*.tmp")) == []

    def test_the_file_is_always_whole_while_it_is_replaced(self, tmp_path: pl.Path) -> None:
        """Never let a reader see a missing or half-written file."""
        dashboard.write(tmp_path, {"seq": 0})
        stop = threading.Event()
        bad: tp.List[str] = []

        def reader() -> None:
            """Read the file over and over, recording every failed read."""
            while not stop.is_set():
                try:
                    json.loads((tmp_path / dashboard.DATA_FILE).read_text())
                except (OSError, ValueError) as exc:
                    bad.append(repr(exc))

        thread = threading.Thread(target=reader)
        thread.start()
        for i in range(300):
            dashboard.write(tmp_path, {"seq": i, "pad": "x" * (i * 97 % 5000)})
        stop.set()
        thread.join()
        assert bad == []

    def test_a_waiting_rebuild_reads_the_database_after_the_first(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        """Make a rebuild that waited for the lock include rows stored meanwhile."""
        lock = (tmp_path / dashboard.LOCK_FILE).open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)

        def second_rebuild() -> None:
            """Rebuild in a second thread, which must wait for the lock."""
            with app.app_context():
                dashboard.rebuild(flask_db.get_db(), tmp_path)

        thread = threading.Thread(target=second_rebuild)
        thread.start()
        time.sleep(0.3)
        assert thread.is_alive(), "the rebuild did not wait for the lock"
        _upload(client, auth_headers, _doc(run_id="42", counts=_counts(WAITING_TESTS)))
        lock.close()
        thread.join(timeout=10)
        written = json.loads((tmp_path / dashboard.DATA_FILE).read_text())
        assert written["all_time"]["tests"] == WAITING_TESTS


class TestUploadHook:
    """Tests for the rebuild that follows a stats upload."""

    def test_an_upload_rebuilds_the_file(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        """Rewrite the dashboard file when a folder is configured."""
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        _upload(client, auth_headers, _doc(counts=_counts(HOOK_TESTS)))
        written = json.loads((tmp_path / dashboard.DATA_FILE).read_text())
        assert written["all_time"]["tests"] == HOOK_TESTS

    def test_no_folder_means_no_rebuild(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Skip the rebuild cleanly when no dashboard folder is configured."""
        calls: tp.List[object] = []
        monkeypatch.setattr(dashboard, "rebuild", lambda *args: calls.append(args))
        assert app.config["DASHBOARD_FOLDER"] is None
        _upload(client, auth_headers, _doc())
        assert calls == []

    def test_a_failed_rebuild_does_not_fail_the_upload(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Keep the upload stored and answered with 200 when the rebuild fails."""
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)

        def broken(*_args: object) -> None:
            """Fail the rebuild as if the disk were full."""
            msg = "disk full"
            raise OSError(msg)

        monkeypatch.setattr(dashboard, "rebuild", broken)
        _upload(client, auth_headers, _doc(run_id="5"))
        with app.app_context():
            count = flask_db.get_db().execute("SELECT COUNT(*) FROM testrun_stats").fetchone()[0]
        assert count == 1


class TestCommand:
    """Tests for the build-dashboard command."""

    def test_the_command_writes_the_data(
        self, app: flask.Flask, seeded: dict, tmp_path: pl.Path
    ) -> None:
        """Write the data file into the configured folder."""
        assert seeded
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        result = _run(app, dashboard.build_dashboard_command)
        assert result.exit_code == 0, result.output
        assert (tmp_path / dashboard.DATA_FILE).is_file()

    def test_the_command_needs_a_folder(self, app: flask.Flask) -> None:
        """Refuse to run when no dashboard folder is configured."""
        result = _run(app, dashboard.build_dashboard_command)
        assert result.exit_code != 0
        assert "DASHBOARD_FOLDER" in result.output
