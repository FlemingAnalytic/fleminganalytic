#!/usr/bin/env bash
# Wait for the CI run of a commit to finish and print each job's result.
#
#   scripts/watch_ci.sh            the run for HEAD
#   scripts/watch_ci.sh <commit>   the run for any commit, short ID or not
#
# Exits 0 if the run succeeded, 1 if it failed or was cancelled, 2 if no run
# appeared for the commit.
#
# The commit is resolved to its full 40-character ID before asking GitHub.
# `gh run list --commit` only matches the full ID: given a short one it
# returns nothing, without an error, so a watcher built on it waits for a run
# that "never" appears (found 2026-12-10, twice).
set -euo pipefail

REPO="${CI_REPO:-FlemingAnalytic/fleminganalytic}"
WORKFLOW="${CI_WORKFLOW:-CI}"
WAIT_FOR_RUN="${CI_WAIT_FOR_RUN:-120}"   # seconds to wait for GitHub to create the run

sha=$(git rev-parse --verify "${1:-HEAD}^{commit}")
short=${sha:0:7}

# A push takes a few seconds to become a run. Wait for it rather than
# deciding on the first look that there is none.
id=""
deadline=$(( $(date +%s) + WAIT_FOR_RUN ))
while :; do
    id=$(gh run list --repo "$REPO" --workflow "$WORKFLOW" --commit "$sha" --limit 1 \
            --json databaseId --jq '.[0].databaseId // empty')
    [ -n "$id" ] && break
    if [ "$(date +%s)" -ge "$deadline" ]; then
        echo "no $WORKFLOW run for $short after ${WAIT_FOR_RUN}s - was it pushed?" >&2
        exit 2
    fi
    sleep 5
done
echo "$WORKFLOW run $id for $short"

gh run watch "$id" --repo "$REPO" --interval 15 >/dev/null 2>&1 || true

gh run view "$id" --repo "$REPO" --json conclusion,jobs --jq '
    "conclusion: \(.conclusion)",
    (.jobs[] | "  \(.name): \(.conclusion) (\(.startedAt[11:19])-\(.completedAt[11:19]))")'

[ "$(gh run view "$id" --repo "$REPO" --json conclusion --jq .conclusion)" = "success" ]
