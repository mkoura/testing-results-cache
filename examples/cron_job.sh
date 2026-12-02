#!/usr/bin/env bash

set -euo pipefail

script_path="$(readlink -f -- "${BASH_SOURCE[0]}")"
cd -- "${script_path%/*}/.."

# Use the same instance directory as the service.
export INSTANCE_PATH="${INSTANCE_PATH:-$HOME/instance}"
if [[ "$INSTANCE_PATH" != /* || ! -d "$INSTANCE_PATH" ]]; then
    printf 'INSTANCE_PATH must point to an existing absolute directory: %s\n' "$INSTANCE_PATH" >&2
    exit 1
fi

# Keep overlapping runs from fetching issues and rotating the log at the same time.
exec 9>"$INSTANCE_PATH/cron_job.lock"
if ! flock -n 9; then
    printf 'Could not acquire the update-impact lock in %s.\n' "$INSTANCE_PATH" >&2
    exit 1
fi

log="$INSTANCE_PATH/cron_job.log"
if [[ -f "$log" ]]; then
    log_size="$(stat -c%s -- "$log")"
    if (( log_size > 256000 )); then
        mv -f -- "$log" "$log.1"
    fi
fi

{
    printf '\nRun on '
    date

    token_file="$INSTANCE_PATH/impact-github-token"
    if [[ -z "${IMPACT_GITHUB_TOKEN:-}" && -f "$token_file" ]]; then
        IMPACT_GITHUB_TOKEN="$(<"$token_file")"
        export IMPACT_GITHUB_TOKEN
    fi

    time .venv/bin/flask --app testing_results_cache.app:create_app update-impact
} >> "$log" 2>&1
