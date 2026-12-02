# Testing results cache for cardano-node-tests

Cache testing results from test runs so failures can be re-tested without re-running whole test run.

## Install

Run the API and public dashboard with one tcache deployment: one Gunicorn
service, one `INSTANCE_PATH`, and one database. The service writes the
dashboard's public data, Caddy serves it, and GitHub Pages hosts the dashboard
page itself.

### Install the application

Create `tcache` user and group

```sh
sudo groupadd tcache
sudo useradd --gid tcache --create-home --comment "testing cache API" tcache
```

Switch to `tcache` user

```sh
sudo -i -u tcache
```

Clone the repo

```sh
git clone https://github.com/mkoura/testing-results-cache.git
cd testing-results-cache
```

Install [uv](https://docs.astral.sh/uv/), then create the virtual environment and install
the package with its dependencies

```sh
make install
```

This creates a `.venv` virtual environment. Activate it with

```sh
. .venv/bin/activate
```

### Setup

The `flask` commands below do not read `start_service.sh`, so they do not
inherit its `INSTANCE_PATH`. Point them at the same directory the service uses,
or they act on a different database and still report success:

```sh
export INSTANCE_PATH="$HOME/instance"
```

Without it, a checkout that still has its `.git` directory falls back to
`instance_dev` next to the code, which is not the deployed database.

Initialize database

```sh
flask --app testing_results_cache.app:create_app init-db
```

`init-db` creates the schema from scratch and drops any existing tables, so
run it only on a new deployment.

Bring an existing database up to the current schema instead with

```sh
flask --app testing_results_cache.app:create_app migrate
```

`migrate` applies only the migrations the database has not seen yet, in one
transaction each, and records each one it applies. Running it twice does
nothing the second time. Add `--dry-run` to list what it would apply and change
nothing.

Check `INSTANCE_PATH` is set first. `migrate` reports success on whatever
database it is pointed at, including an empty one it just created.

Add user(s)

```sh
$ flask --app testing_results_cache.app:create_app add-user --username team
Password:
Repeat for confirmation:
Added user team.
```

### Enable the public dashboard

To publish dashboard data, create a dedicated output directory outside the
instance directory. Run this as an administrator:

```sh
sudo install -d -o tcache -g tcache -m 0755 /srv/tcache-dashboard
```

As `tcache`, add this setting to the same `$INSTANCE_PATH/config.py` the API
uses. Create the file if it does not exist:

```python
DASHBOARD_FOLDER = "/srv/tcache-dashboard"
```

With the virtual environment active and `INSTANCE_PATH` still set, build the
initial file from the shared database:

```sh
flask --app testing_results_cache.app:create_app build-dashboard
```

If the API is already deployed, reuse its instance directory and database.
Skip `init-db` and run `sudo systemctl restart tcache` after changing
`config.py`. See [Public dashboard](#public-dashboard) for the optional GitHub
issue counts.

### Run the service

As `tcache`, copy `start_service.sh` to the checkout root:

```sh
cp examples/start_service.sh .
```

As an administrator, install the systemd unit and start the service. If you
used a custom `INSTANCE_PATH`, set the same absolute path with `Environment=`
in the unit's `[Service]` section. Check that `ExecStart` points to your
checkout:

```sh
sudo cp /home/tcache/testing-results-cache/examples/tcache.service /etc/systemd/system/tcache.service
sudo vim /etc/systemd/system/tcache.service
sudo systemctl daemon-reload
sudo systemctl enable --now tcache
```

### Publish the API and dashboard data

Configure [Caddy](https://caddyserver.com/) in `/etc/caddy/Caddyfile`. The API
site forwards requests to the tcache service. The dashboard data site serves
the public JSON files directly from disk. Use your own hostnames, and set
`Access-Control-Allow-Origin` to the origin that hosts the dashboard page.
If you are deploying only the API, omit the `dashboard.example.org` block.

```caddyfile
cardano-tests-api-2-70-224-86.nip.io {
    redir /tcache /tcache/ 308

    handle_path /tcache/* {
        reverse_proxy 127.0.0.1:8000
    }

    respond 404
}

dashboard.example.org {
    handle /dashboard.json {
        root * /srv/tcache-dashboard
        encode gzip
        header {
            Access-Control-Allow-Origin https://tests.cardano.intersectmbo.org
            X-Content-Type-Options nosniff
            Referrer-Policy no-referrer
        }
        file_server
    }

    respond 404
}
```

Validate the configuration and reload Caddy:

```sh
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl reload caddy
```

`handle_path` strips `/tcache` before forwarding the request to Flask. Set
`TCACHE_URL` to `https://cardano-tests-api-2-70-224-86.nip.io/tcache`. Clients
append endpoints such as `/results/...` or `/stats` to this base URL.

Set the GitHub Pages dashboard's `dashboard-data` meta tag to the public
`dashboard.json` URL, for example `https://dashboard.example.org/dashboard.json`.
See [Sync analyzer](#sync-analyzer) to publish analyzer data on a separate
hostname through the same service.

## Run the service for local development

Make sure to activate python virtual env and finish setup steps first.

```sh
flask --app 'testing_results_cache.app:create_app()' --debug run
```

## Queries

Set `TCACHE_URL` to the deployment's API base URL. For Flask running directly
on your machine, use:

```sh
export TCACHE_URL=http://localhost:5000
```

Submit results:

```sh
curl -X PUT --fail-with-body -u username:password \
  "${TCACHE_URL%/}/results/testrun1/1/import" -F "junitxml=@/home/user/path/to/junit.xml"
```

Get passed tests in given testrun:

```sh
curl -u username:password "${TCACHE_URL%/}/results/testrun1/passed"
```

Get passed tests in given testrun formatted as pytest nodeid:

```sh
curl -u username:password "${TCACHE_URL%/}/results/testrun1/pypassed"
```

Get tests that need re-run in given testrun:

```sh
curl -u username:password "${TCACHE_URL%/}/results/testrun1/rerun"
```

Get tests formatted as pytest nodeid that need re-run in given testrun:

```sh
curl -u username:password "${TCACHE_URL%/}/results/testrun1/pyrerun"
```

## Nightly run history

Separate from `/results`: stores raw JUnit XML per testrun+job without parsing
it, so failure history can be inspected later (e.g. by an AI failure-analysis
step). One upload per testrun+job. History is not pruned on a schedule; see
[Pruning old history](#pruning-old-history) below. A hard crash mid-upload can
leave stale `.upload-*.tmp` files under the history folder; they are safe to
delete.

Upload the JUnit XML for a nightly job:

```sh
curl -X PUT --fail-with-body -u username:password \
  "${TCACHE_URL%/}/history/testrun1/job1" -F "junitxml=@/home/user/path/to/junit.xml"
```

List recorded jobs for a testrun within the last N days (default 5):

```sh
curl -u username:password "${TCACHE_URL%/}/history/testrun1?days=7"
```

Download the stored JUnit XML for a job:

```sh
curl -u username:password "${TCACHE_URL%/}/history/testrun1/job1/xml"
```

## Pruning old history

Remove history entries older than a number of days. This deletes both the
`history` row and its stored XML.

```sh
flask --app testing_results_cache.app:create_app prune-history --days 90
```

Use `--dry-run` first to list what would go. The command also reports any
stored file that no `history` row mentions, which is what a crash between the
delete and the unlink leaves behind. Those files are safe to delete; uploads
still in flight are not listed.

If a file cannot be deleted, the command says so and exits non-zero. Its row is
already gone by then, so a later run will not retry it: remove those files by
hand.

Nothing runs this for you. Put it in a cron job or a systemd timer if the
history folder needs to stay bounded.

## Sync-test results cache

Separate again from `/results` and `/history`: caches the results zip of one
cardano-sync-tests run per row. A run is the cardano-node version in the URL
plus two form fields, `environment` (the network, such as `mainnet`) and
`started` (when the sync started, ISO 8601 with a UTC offset). A new upload
for the same run replaces whatever was stored for it before, rather than
being rejected as a duplicate; a second run of a version, or the same version
on another network, is a second row. The upload stores the zip as it is. The
[sync analyzer](#sync-analyzer) reads it afterwards.

Stop the service and run `flask --app testing_results_cache.app:create_app
migrate` before starting the updated version. Migration
`005_sync_zip_revision.sql` lets new uploads use `<id>.<revision>.zip` in the
sync-results folder.
SQLite records the revision with the upload timestamp and facts, so readers
only see the new file after the upload commits. Existing `<id>.zip` files
remain readable in place. If you have files from before migration 004,
rename `<version>.zip` to `<id>.zip` and run
`build-sync-analyzer --refresh-facts`.

The service removes the previous revision after a successful upload. An
interrupted upload or failed cleanup can leave temporary or unreferenced
files. With the service stopped, use the row's `id` and `zip_revision` to
identify the committed file before removing anything. A null revision means
the committed filename is `<id>.zip`. If that file is missing or corrupt
and an older `<id>.zip.prev` exists, check the backup before discarding it.

Upload the results zip of a run:

```sh
curl -X PUT --fail-with-body -u username:password "${TCACHE_URL%/}/sync-results/11.1.0" \
  -F "syncresults=@/home/user/path/to/sync_results.zip" \
  -F "environment=mainnet" -F "started=2026-08-19T18:11:28+00:00"
```

List every run that currently has a stored entry, newest start first:

```sh
curl -u username:password "${TCACHE_URL%/}/sync-results"
```

Download the stored zip of run 3:

```sh
curl -u username:password "${TCACHE_URL%/}/sync-results/3/zip"
```

## Per-run test statistics

Stores the test counts for one run, as a small JSON document that the client
computes from its allure results. No test report is parsed here. A run is
identified by `project`, `testrun_name`, `run_id`, `step` and `origin`
together. A re-upload with the same five fields replaces the row.

Create a user for the uploader. The password is the token:

```sh
flask --app testing_results_cache.app:create_app add-user --username stats
```

Upload the counts for one run:

```sh
curl -X PUT --fail-with-body -u stats:token "${TCACHE_URL%/}/stats" \
  -H 'Content-Type: application/json' -d '{
  "schema": 1,
  "project": "cardano-node-tests",
  "testrun_name": "node-10.5.0",
  "run_id": "1234",
  "step": "main",
  "origin": "ci",
  "timestamp": "2026-05-31T00:39:35+01:00",
  "duration": 4527.316,
  "exit_code": 0,
  "filtered": false,
  "release": false,
  "counts": {"total": 2145, "passed": 1892, "failed": 0, "broken": 0, "skipped": 253},
  "quality": {"never_run": 0, "no_history_id": 0, "read_errors": 0},
  "versions": {"cardano_node": "10.5.0", "cardano_cli": "10.11.1.0", "cardano_db_sync": null},
  "commands": {"count": 213130, "submits": 9990, "coverage_pct": 31.01}
}'
```

`step` defaults to `main`. `quality.never_run` is required and is a subset of
`skipped`. `release` marks a run of a tagged release and `commands.submits`
counts the submitted transactions. Other fields are stored but not returned.
The body is capped at 64 kB.

Read the totals, or list the runs newest first. `project`, `origin` (`ci` or
`local`) and `days` (1 to 366) are optional filters on both routes.
`/stats/runs` also takes `limit` (1 to 1000):

```sh
curl -u stats:token "${TCACHE_URL%/}/stats?project=cardano-node-tests&origin=ci&days=30"
curl -u stats:token "${TCACHE_URL%/}/stats/runs?project=cardano-node-tests&limit=20"
```

The totals include a derived `other` count. A non-zero `never_run` means
interrupted runs are included, so the totals are a lower bound.

## Public dashboard

A public page shows how much testing runs: test runs, tests executed, test
time and CLI invocations, releases tested, and the issues our testing found
upstream. It shows no pass or fail results. The page itself lives in the
`cardano-node-tests` repository and is served by its GitHub Pages site. This
service publishes only the page's data, `dashboard.json`, and it is off until
`DASHBOARD_FOLDER` is set.

After each stats upload, tcache rewrites `dashboard.json` in that folder.
Caddy serves the file directly to dashboard visitors. See
[Enable the public dashboard](#enable-the-public-dashboard) for setup.

To include GitHub issue counts, set the authors in `$INSTANCE_PATH/config.py`:

```python
IMPACT_AUTHORS = ["mkoura", "ArturWieczorek", "OlufemiAdeOlusile", "saratomaz"]
```

The other impact settings have defaults: `IMPACT_OWNER` (`"IntersectMBO"`,
the organisation whose public repositories are searched),
`IMPACT_EXCLUDE_REPOS` (our own test repositories, left out of the search),
`IMPACT_LABELLED` (`[["cardano-node-tests", "upstream bug"]]`, repositories
and labels of issues filed by us for problems with no upstream issue) and
`IMPACT_FILE` (where the fetched issues are stored, in the instance folder).

Fetch the issues found by our testing from GitHub and rebuild the data. Only
public repositories are searched. A read-only GitHub token raises the search
rate limit. For a manual run, set it in the `IMPACT_GITHUB_TOKEN` environment
variable rather than in `config.py`:

```sh
IMPACT_GITHUB_TOKEN=<token> flask --app testing_results_cache.app:create_app update-impact
```

If GitHub cannot be reached, the command exits non-zero and the stored issues
stay as they were.

To update daily at 03:00, add the entry from [examples/crontab](examples/crontab)
with `crontab -e` as `tcache` after running `make install`. Adjust the command
path if the checkout is outside `$HOME/testing-results-cache`.

The script defaults to `$HOME/instance`. For a custom deployment, prefix the
cron command with `INSTANCE_PATH=/absolute/path/to/instance`, using the same
directory as the service. To supply an optional token, save it on its own
line in `$INSTANCE_PATH/impact-github-token` with file permissions `0600`.
The script uses the checkout's `.venv` and writes output to
`$INSTANCE_PATH/cron_job.log`, keeping one rotated copy.

The stats come from `cardano-node-tests`, which uploads them at the end of each
test run when its `ENABLE_TCACHE_STATS` repository variable is set.
`cardano-sync-tests` uploads its runs the same way. They count as two more test
types, node sync and db-sync, with the sync time as their test time, and the
"Sync tests" panel adds the network and version detail.

### Try the dashboard locally

With the virtual environment active (see [Install](#install)), use a separate
instance, because `init-db` drops every table:

```sh
export INSTANCE_PATH="$HOME/tcache-local/instance"
mkdir -p "$INSTANCE_PATH" "$HOME/tcache-local/site"
echo "DASHBOARD_FOLDER = '$HOME/tcache-local/site'" > "$INSTANCE_PATH/config.py"
flask --app testing_results_cache.app:create_app init-db
flask --app testing_results_cache.app:create_app add-user --username ci
flask --app testing_results_cache.app:create_app build-dashboard
flask --app 'testing_results_cache.app:create_app()' --debug run
```

Copy the page from a `cardano-node-tests` checkout
(`src_docs/source/extra/dashboard/`) into the same folder, set the `content`
of the `dashboard-data` meta tag in its `index.html` to `dashboard.json`, then
serve the folder in a second terminal and open `http://localhost:8995/`:

```sh
python3 -m http.server 8995 --bind 127.0.0.1 --directory "$HOME/tcache-local/site"
```

The page fills as stats arrive. Upload them with the `curl` example under
[Per-run test statistics](#per-run-test-statistics), with a recent `timestamp`
so the run shows in the charts and not only in the all-time totals, or from a
`cardano-node-tests` checkout with `ENABLE_TCACHE_STATS=true`,
`TCACHE_BASIC_AUTH=ci:<password>` and `TCACHE_URL=http://127.0.0.1:5000`
set.

## Sync analyzer

A public page lets a visitor pick one to four stored sync runs, see their
graphs on one set of axes with a table of numbers, and download each run's
zip. Like the dashboard, the page lives in the `cardano-node-tests` repository
(`src_docs/source/extra/sync-analyzer/`) and this service publishes only its
data. The browser draws the interactive charts with Plotly.js. It uses these
public inputs:

- `sync_analyzer.json` in `DASHBOARD_FOLDER`: every stored run with the
  numbers read from its `node_sync_results.json`. Rewritten after each
  sync-results upload, like `dashboard.json`.
- `GET /sync-analyzer/runs/<id>/series.json`: chart data for one selected run.
  The service reads `node_sync_results.json` from the stored ZIP, prepares
  progress by elapsed time, heap and smoothed CPU by slot, timing by epoch and
  era, and the era boundaries. The response includes the upload timestamp
  from the run index. The service caches results per upload and supports
  `ETag` revalidation. Older runs can use this endpoint if their ZIP already
  contains a readable `node_sync_results.json`. The chart endpoint accepts
  result members up to 32 MiB uncompressed; larger ZIPs can still be downloaded.
- `GET /sync-analyzer/runs/<id>/zip`: the stored zip of a run, without login.

### Publish the analyzer backend

Keep the analyzer page on the docs site. Add a separate site block to
`/etc/caddy/Caddyfile` for its run index, chart data, and ZIP downloads.
This example uses `analyzer-3-74-115-22.nip.io`. Substitute your analyzer
hostname, `DASHBOARD_FOLDER`, and docs origin if they differ.

```caddyfile
analyzer-3-74-115-22.nip.io {
    encode gzip

    header {
        Access-Control-Allow-Origin https://tests.cardano.intersectmbo.org
        Access-Control-Expose-Headers Retry-After
        X-Content-Type-Options nosniff
        Referrer-Policy no-referrer
    }

    handle /sync_analyzer.json {
        root * /srv/tcache-dashboard
        file_server
    }

    handle /sync-analyzer/runs/* {
        reverse_proxy 127.0.0.1:8000
    }

    handle {
        respond 404
    }
}
```

Use `handle` for `/sync-analyzer/runs/*` so Caddy forwards the full path to
Gunicorn. Caddy reads `sync_analyzer.json` from the same directory as before.
If the file does not exist yet, see [Rebuild the run index](#rebuild-the-run-index)
before publishing the page.

Validate and reload Caddy as in
[Publish the API and dashboard data](#publish-the-api-and-dashboard-data),
then check the index from the docs origin:

```sh
curl -fsSI -H 'Origin: https://tests.cardano.intersectmbo.org' \
  https://analyzer-3-74-115-22.nip.io/sync_analyzer.json
```

Expect HTTP `200` and `Access-Control-Allow-Origin` set to the docs origin.
The backend hostname returns `404` at `/` because it serves data only.

In the docs repository, set the `sync-analyzer-data` meta tag in
`src_docs/source/extra/sync-analyzer/index.html` before publishing:

```html
<meta name="sync-analyzer-data" content="https://analyzer-3-74-115-22.nip.io/sync_analyzer.json">
```

The page derives the chart and ZIP URLs from this address. If the published
page still uses the dashboard hostname, keep the index and run routes
available there until the page switches. Then remove `/sync_analyzer.json`
and any analyzer run handler from the dashboard site block. Leave the JSON
file in `DASHBOARD_FOLDER` for the analyzer hostname to serve.

### Chart data format

The series response has `schema`, `run_id`, and `uploaded`, followed by these
fields. A missing measurement is omitted from its series, and a series may
be empty:

| Field | Values |
| --- | --- |
| `progress` | `[seconds since start, slot]` pairs |
| `heap_by_slot` | `[slot, heap GiB]` pairs |
| `cpu_by_slot` | `[first slot in band, mean CPU percent]` pairs |
| `epoch_seconds` | `[epoch, sync seconds]` pairs |
| `era_seconds` | Era name to sync seconds |
| `era_start_slots` | Era name to first slot |

For Preview, era markers use the network's fixed 86,400-slot epochs from
epoch zero. On other networks, era markers are omitted when a resumed run
does not provide enough history to place them on the absolute slot axis.

### Rebuild the run index

From the backend checkout, set `INSTANCE_PATH` to the same directory the
service uses and build the run index from the database:

```sh
flask --app testing_results_cache.app:create_app build-sync-analyzer
```

Use `--refresh-facts` to read every ZIP again, for example after renaming
ZIPs from before migration 004. If a ZIP cannot be read or is replaced
during the refresh, the command reports that run and leaves its stored
facts alone:

```sh
flask --app testing_results_cache.app:create_app build-sync-analyzer --refresh-facts
```

## Run tests

```sh
make test
```

### Check a deployment

Export `TCACHE_URL` (the API base URL, for example
`https://cardano-tests-api-2-70-224-86.nip.io/tcache`) and `TCACHE_BASIC_AUTH`
(`username:password`), then run:

```sh
uv run pytest tests/test_deployment.py
```

These smoke tests are also collected by `make test` and are skipped if either
variable is missing or empty. They use only read-only GET endpoints and work
with an empty database.

## Run linters

```sh
make lint
```

Runs the same hooks CI runs. `make init-lint` installs them as a git pre-commit
hook if you want them on every commit.
