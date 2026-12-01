"""Tests for the public sync analyzer (sync_analyzer.py)."""

import http
import io
import json
import pathlib as pl
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import timedelta

import click
import flask
import flask.testing
import pytest
from click.testing import CliRunner
from click.testing import Result

from testing_results_cache import flask_db
from testing_results_cache import sync_analyzer

STARTED = "2026-10-28T12:38:51+00:00"
# Four samples; the last one has no RSS reading, so three RSS samples.
RESULTS = {
    "env": "mainnet",
    "tag_no1": "11.2.0",
    "cli_version1": "cardano-cli 11.6.0.0 - linux-x86_64 - ghc-9.6",
    "start_sync_time1": "2026-10-28T12:38:51+00:00",
    "end_sync_time1": "2026-10-30T01:22:26+00:00",
    "sync_time_seconds1": 132111,
    "last_slot_no1": 170000000,
    "chain_size_bytes": 239700000000,
    "no_of_cpu_cores": 32,
    "total_ram_in_GB": 134,
    "platform_release": "6.18.34",
    "babbage_sync_duration_secs": 61644,
    "babbage_sync_speed_sps": 995,
    "conway_sync_duration_secs": 20000,
    "conway_sync_speed_sps": 3412,
    "log_values": {
        "2026-10-28 12:39:36+00:00": {"tip": 60, "heap_ram": 1.0, "rss_ram": 1000.0, "cpu": 10.0},
        "2026-10-28 12:39:46+00:00": {"tip": 80, "heap_ram": 1.0, "rss_ram": 4000.0, "cpu": 160.0},
        "2026-10-28 12:39:56+00:00": {"tip": 90, "heap_ram": 1.0, "rss_ram": 3000.0, "cpu": 150.0},
        "2026-10-28 12:40:06+00:00": {"tip": 95, "heap_ram": 1.0, "rss_ram": 0.0, "cpu": 0.0},
    },
    # Epoch 493 takes 3,066 s against neighbours of about 300 s.
    "sync_duration_per_epoch": {
        "490": 300,
        "491": 310,
        "492": 320,
        "493": 3066,
        "494": 330,
        "495": 340,
        "496": 350,
    },
}
SLOW_EPOCH = 493
EPOCHS = 7
MEDIAN_CPU = 80.0
P95_CPU = 160.0
RSS_END = 3000.0
RSS_PEAK = 4000.0


def _zip(results: object = RESULTS, member: str = "node_sync_results.json") -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(member, json.dumps(results) if not isinstance(results, bytes) else results)
    return buffer.getvalue()


def _upload(
    client: flask.testing.FlaskClient,
    headers: dict,
    version: str,
    content: bytes | None = None,
    environment: str = "mainnet",
    started: str = STARTED,
) -> int:
    """Upload a run through the real route and return its id."""
    resp = client.put(
        f"/sync-results/{version}",
        headers=headers,
        data={
            "syncresults": (io.BytesIO(content or _zip()), "sync_results.zip"),
            "environment": environment,
            "started": started,
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == http.HTTPStatus.OK, resp.data
    run_id: int = resp.get_json()["id"]
    return run_id


def _run(app: flask.Flask, command: click.Command, *args: str) -> Result:
    """Invoke a click command inside the app context it expects."""
    with app.app_context():
        return CliRunner().invoke(command, list(args), obj=app)


def _make_legacy_upload(app: flask.Flask, run_id: int) -> pl.Path:
    """Put the run's ZIP at its pre-migration path."""
    folder = pl.Path(app.config["SYNC_RESULTS_FOLDER"])
    (revision,) = folder.glob(f"{run_id}.*.zip")
    legacy = folder / f"{run_id}.zip"
    revision.rename(legacy)
    with app.app_context():
        conn = flask_db.get_db()
        conn.execute("UPDATE sync_results SET zip_revision = NULL WHERE id = ?", (run_id,))
        conn.commit()
    return legacy


class TestFacts:
    def test_the_facts_of_a_results_file(self) -> None:
        facts = sync_analyzer.facts_from_results(RESULTS)
        assert facts == {
            "node": "11.2.0",
            "cli": "11.6.0.0",
            "started": "2026-10-28T12:38:51+00:00",
            "ended": "2026-10-30T01:22:26+00:00",
            "seconds": 132111,
            "last_slot": 170000000,
            "last_epoch": 496,
            "epochs": EPOCHS,
            "chain_bytes": 239700000000,
            "cores": 32,
            "ram_gb": 134,
            "kernel": "6.18.34",
            "eras": {
                "babbage": {"seconds": 61644, "slots_per_second": 995},
                "conway": {"seconds": 20000, "slots_per_second": 3412},
            },
            "rss_peak_bytes": RSS_PEAK,
            "rss_end_bytes": RSS_END,
            "cpu_median": MEDIAN_CPU,
            "cpu_p95": P95_CPU,
            "slow_epochs": [{"epoch": SLOW_EPOCH, "seconds": 3066.0, "neighbours": 325.0}],
        }


class TestIndex:
    """The run list the page reads, written after each upload."""

    def test_an_upload_writes_the_index_with_the_facts(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        run_id = _upload(client, auth_headers, "11.2.0")

        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert written["schema"] == sync_analyzer.SCHEMA
        assert written["max_pick"] == sync_analyzer.MAX_PICK
        [run] = written["runs"]
        assert run["id"] == run_id
        assert run["environment"] == "mainnet"
        assert run["version"] == "11.2.0"
        assert run["label"] == "11.2.0"
        assert run["started"] == STARTED
        assert run["zip_bytes"] == len(_zip())
        assert run["facts"]["seconds"] == RESULTS["sync_time_seconds1"]
        assert run["facts"]["slow_epochs"][0]["epoch"] == SLOW_EPOCH

    def test_a_zip_without_a_results_file_is_listed_without_facts(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        _upload(client, auth_headers, "13.6.0.5", content=_zip(member="db_sync_results.json"))

        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert written["runs"][0]["facts"] is None

    def test_a_results_file_with_a_number_json_cannot_carry_is_listed_without_facts(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        """Python reads 1e999 as infinity, which the index file cannot hold."""
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        _upload(
            client, auth_headers, "11.2.0", content=_zip(results=b'{"sync_time_seconds1": 1e999}')
        )
        _upload(client, auth_headers, "11.1.0")

        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert [(run["version"], run["facts"] is None) for run in written["runs"]] == [
            ("11.1.0", False),
            ("11.2.0", True),
        ]

    def test_a_results_file_that_is_not_json_is_listed_without_facts(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        _upload(client, auth_headers, "11.2.0", content=_zip(results=b"{not json"))

        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert written["runs"][0]["facts"] is None

    def test_no_folder_means_no_index(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """Skip the index cleanly when no dashboard folder is configured."""
        calls: list = []
        monkeypatch.setattr(sync_analyzer, "rebuild_index", lambda *args: calls.append(args))
        assert app.config["DASHBOARD_FOLDER"] is None
        _upload(client, auth_headers, "11.2.0")
        assert calls == []

    def test_the_command_writes_the_index(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        _upload(client, auth_headers, "11.2.0")
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)

        result = _run(app, sync_analyzer.build_sync_analyzer_command)
        assert result.exit_code == 0, result.output
        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert [run["version"] for run in written["runs"]] == ["11.2.0"]

    @pytest.mark.parametrize("legacy", [False, True])
    def test_the_command_can_read_the_facts_again(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
        legacy: bool,
    ) -> None:
        run_id = _upload(client, auth_headers, "11.2.0")
        if legacy:
            _make_legacy_upload(app, run_id)
        with app.app_context():
            conn = flask_db.get_db()
            conn.execute("UPDATE sync_results SET facts = NULL WHERE id = ?", (run_id,))
            conn.commit()
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)

        result = _run(app, sync_analyzer.build_sync_analyzer_command, "--refresh-facts")
        assert result.exit_code == 0, result.output
        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert written["runs"][0]["facts"]["node"] == "11.2.0"

    def test_a_refresh_cannot_overwrite_facts_from_a_new_upload(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        run_id = _upload(client, auth_headers, "11.2.0")
        (original,) = pl.Path(app.config["SYNC_RESULTS_FOLDER"]).glob("*.zip")
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        read_facts = sync_analyzer.read_facts
        new_seconds = 123
        replacement = _zip({**RESULTS, "babbage_sync_duration_secs": new_seconds})

        def reupload_after_read(path: pl.Path) -> dict | None:
            facts = read_facts(path)
            if path == original:
                # The upload needs a separate Flask context and database connection.
                with ThreadPoolExecutor(max_workers=1) as pool:
                    uploaded = pool.submit(
                        _upload, app.test_client(), auth_headers, "11.2.0", replacement
                    )
                    assert uploaded.result() == run_id
            return facts

        monkeypatch.setattr(sync_analyzer, "read_facts", reupload_after_read)
        result = _run(app, sync_analyzer.build_sync_analyzer_command, "--refresh-facts")

        assert result.exit_code == 0, result.output
        assert f"Run {run_id}: zip changed during refresh" in result.output
        index = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        (run,) = index["runs"]
        series = client.get(f"/sync-analyzer/runs/{run_id}/series.json").get_json()
        assert run["uploaded"] == series["uploaded"]
        assert run["facts"]["eras"]["babbage"]["seconds"] == new_seconds
        assert series["era_seconds"]["babbage"] == new_seconds

    def test_the_command_keeps_the_facts_of_a_zip_it_cannot_read(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        """A zip replaced by garbage on disk must not wipe the numbers already stored."""
        run_id = _upload(client, auth_headers, "11.2.0")
        (path,) = pl.Path(app.config["SYNC_RESULTS_FOLDER"]).glob("*.zip")
        path.write_bytes(b"garbage")
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)

        result = _run(app, sync_analyzer.build_sync_analyzer_command, "--refresh-facts")
        assert result.exit_code == 0, result.output
        assert f"Run {run_id}: no readable facts" in result.output
        written = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert written["runs"][0]["facts"]["node"] == "11.2.0"

    def test_the_command_needs_a_folder(self, app: flask.Flask) -> None:
        result = _run(app, sync_analyzer.build_sync_analyzer_command)
        assert result.exit_code != 0
        assert "DASHBOARD_FOLDER" in result.output


class TestZipDownload:
    def test_a_visitor_downloads_a_run_without_logging_in(
        self, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        archive = _zip()
        run_id = _upload(client, auth_headers, "11.2.0", content=archive)

        with client.get(f"/sync-analyzer/runs/{run_id}/zip") as resp:
            assert resp.status_code == http.HTTPStatus.OK
            assert resp.mimetype == "application/zip"
            assert resp.data == archive
            assert "sync_results-mainnet-11.2.0.zip" in resp.headers["Content-Disposition"]

    def test_an_unknown_run_is_404(self, client: flask.testing.FlaskClient) -> None:
        resp = client.get("/sync-analyzer/runs/42/zip")
        assert resp.status_code == http.HTTPStatus.NOT_FOUND
        assert resp.get_json()["message"] == "No sync results found for this run"


class TestSeries:
    def test_series_come_from_the_uploaded_results(
        self, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        started = datetime.fromisoformat(STARTED)
        log_values = {
            (started + timedelta(seconds=i + 10)).isoformat(): {
                "tip": 1_000_000 + i,
                "cpu": 0.0 if i == 0 else 100.0,
                "heap_ram": 0 if i == 0 else 2 * 1024**3,
            }
            for i in range(20)
        }
        # A partial band is not charted, even when it has a large CPU reading.
        log_values[(started + timedelta(seconds=30)).isoformat()] = {"tip": 2_000_000, "cpu": 600}
        results = {
            **RESULTS,
            "log_values": log_values,
            "byron_start_epoch": 2,
            "byron_slots_in_era": 64800,
            "shelley_start_epoch": 5,
            "shelley_slots_in_era": 864000,
            "allegra_start_epoch": 7,
            "allegra_slots_in_era": 432000,
            "byron_sync_duration_secs": 0,
        }
        run_id = _upload(client, auth_headers, "11.2.0", content=_zip(results))

        response = client.get(f"/sync-analyzer/runs/{run_id}/series.json")

        assert response.status_code == http.HTTPStatus.OK
        assert response.mimetype == "application/json"
        data = response.get_json()
        assert data["schema"] == 1
        assert data["run_id"] == run_id
        assert data["progress"][0] == [10, 1_000_000]
        assert data["progress"][-1] == [30, 2_000_000]
        assert data["heap_by_slot"] == [[1_000_000 + i, 2] for i in range(1, 20)]
        assert data["cpu_by_slot"] == [[1_000_000, 95]]
        assert data["epoch_seconds"][3] == [SLOW_EPOCH, 3066]
        assert data["era_seconds"] == {"byron": 0, "babbage": 61644, "conway": 20000}
        assert data["era_start_slots"] == {"shelley": 108000, "allegra": 972000}
        assert "log_values" not in data

    def test_etag_revalidates_but_replacing_the_upload_returns_new_series(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        tmp_path: pl.Path,
    ) -> None:
        app.config["DASHBOARD_FOLDER"] = str(tmp_path)
        run_id = _upload(client, auth_headers, "11.2.0")
        url = f"/sync-analyzer/runs/{run_id}/series.json"
        first = client.get(url)
        conditional = {"If-None-Match": first.headers["ETag"]}
        assert first.cache_control.no_cache
        assert client.get(url, headers=conditional).status_code == http.HTTPStatus.NOT_MODIFIED
        index = json.loads((tmp_path / sync_analyzer.INDEX_FILE).read_text())
        assert first.get_json()["uploaded"] == index["runs"][0]["uploaded"]

        replaced = _upload(
            client,
            auth_headers,
            "11.2.0",
            content=_zip({**RESULTS, "start_sync_time1": "not a timestamp"}),
        )
        assert replaced == run_id
        updated = client.get(url, headers=conditional)
        assert updated.status_code == http.HTTPStatus.OK
        assert updated.headers["ETag"] != first.headers["ETag"]
        assert updated.get_json()["progress"][0] == [0, 60]
        assert updated.get_json()["uploaded"] != first.get_json()["uploaded"]

    def test_missing_run_returns_404(self, client: flask.testing.FlaskClient) -> None:
        response = client.get("/sync-analyzer/runs/42/series.json")
        assert response.status_code == http.HTTPStatus.NOT_FOUND

    @pytest.mark.parametrize(
        ("results", "member", "status"),
        [
            (RESULTS, "db_sync_results.json", http.HTTPStatus.NOT_FOUND),
            (b"not JSON", "node_sync_results.json", http.HTTPStatus.UNPROCESSABLE_ENTITY),
            ([], "node_sync_results.json", http.HTTPStatus.UNPROCESSABLE_ENTITY),
            (
                {"log_values": {"bad": {"tip": float("inf")}}},
                "node_sync_results.json",
                http.HTTPStatus.UNPROCESSABLE_ENTITY,
            ),
        ],
    )
    def test_unavailable_series_returns_a_json_error(
        self,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        results: object,
        member: str,
        status: http.HTTPStatus,
    ) -> None:
        run_id = _upload(client, auth_headers, "11.2.0", content=_zip(results, member))

        response = client.get(f"/sync-analyzer/runs/{run_id}/series.json")

        assert response.status_code == status
        assert response.get_json()["message"]

    def test_a_legacy_backup_does_not_hide_the_committed_zip(
        self, app: flask.Flask, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        run_id = _upload(client, auth_headers, "11.2.0")
        url = f"/sync-analyzer/runs/{run_id}/series.json"
        legacy = _make_legacy_upload(app, run_id)
        backup = legacy.with_suffix(".zip.prev")
        backup.write_bytes(_zip({**RESULTS, "babbage_sync_duration_secs": 123}))

        response = client.get(url)

        assert response.status_code == http.HTTPStatus.OK
        assert (
            response.get_json()["era_seconds"]["babbage"] == RESULTS["babbage_sync_duration_secs"]
        )
        new_seconds = 456
        replacement = _zip({**RESULTS, "babbage_sync_duration_secs": new_seconds})
        _upload(client, auth_headers, "11.2.0", content=replacement)
        assert client.get(url).get_json()["era_seconds"]["babbage"] == new_seconds
        assert not legacy.exists()
        assert backup.exists()

    @pytest.mark.parametrize("old_zip_missing", [False, True])
    def test_reupload_is_invisible_until_commit(
        self,
        app: flask.Flask,
        client: flask.testing.FlaskClient,
        auth_headers: dict,
        monkeypatch: pytest.MonkeyPatch,
        old_zip_missing: bool,
    ) -> None:
        run_id = _upload(client, auth_headers, "11.2.0")
        url = f"/sync-analyzer/runs/{run_id}/series.json"
        if old_zip_missing:
            (path,) = pl.Path(app.config["SYNC_RESULTS_FOLDER"]).glob("*.zip")
            path.unlink()

        renamed = threading.Event()
        release = threading.Event()
        rename = pl.Path.rename

        def pause_after_rename(path: pl.Path, target: pl.Path) -> pl.Path:
            result = rename(path, target)
            renamed.set()
            assert release.wait(timeout=10), "Test did not release the upload"
            return result

        monkeypatch.setattr(pl.Path, "rename", pause_after_rename)
        old_seconds = RESULTS["babbage_sync_duration_secs"]
        new_seconds = 123
        replacement = _zip({**RESULTS, "babbage_sync_duration_secs": new_seconds})
        with ThreadPoolExecutor(max_workers=1) as pool:
            upload = pool.submit(_upload, app.test_client(), auth_headers, "11.2.0", replacement)
            try:
                assert renamed.wait(timeout=5)
                response = client.get(url)
                if old_zip_missing:
                    assert response.status_code == http.HTTPStatus.NOT_FOUND
                else:
                    assert response.status_code == http.HTTPStatus.OK
                    assert response.get_json()["era_seconds"]["babbage"] == old_seconds
            finally:
                release.set()
            assert upload.result() == run_id

        response = client.get(url)
        assert response.status_code == http.HTTPStatus.OK
        assert response.get_json()["era_seconds"]["babbage"] == new_seconds

    def test_a_resumed_mainnet_run_omits_era_guides_without_a_known_offset(
        self, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        results = {
            **RESULTS,
            "babbage_start_epoch": 400,
            "babbage_slots_in_era": 46_224_000,
            "conway_start_epoch": 507,
            "conway_slots_in_era": 432_000,
        }
        run_id = _upload(client, auth_headers, "11.2.0", content=_zip(results))
        series = client.get(f"/sync-analyzer/runs/{run_id}/series.json").get_json()
        assert series["era_start_slots"] == {}
        assert series["era_seconds"]["conway"] == results["conway_sync_duration_secs"]

    def test_preview_uses_absolute_slots_for_resumed_era_guides(
        self, client: flask.testing.FlaskClient, auth_headers: dict
    ) -> None:
        results = {
            "babbage_start_epoch": 14,
            "babbage_slots_in_era": 54_604_800,
            "conway_start_epoch": 646,
            "conway_slots_in_era": 73_699_200,
            "conway_sync_duration_secs": 20000,
        }
        run_id = _upload(client, auth_headers, "11.2.3", _zip(results), environment="preview")
        series = client.get(f"/sync-analyzer/runs/{run_id}/series.json").get_json()
        assert series["era_start_slots"] == {"conway": 55_814_400}
