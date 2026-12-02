#!/bin/bash
# Twice-daily Around New Jersey snapshot refresh.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
LOCK="/tmp/around-nj-refresh.lock"
PYTHON="${ROOT}/venv/bin/python"
LOG_DIR="${ROOT}/logs"
mkdir -p "$LOG_DIR" drafts

notify() {
  if command -v jawn-ops >/dev/null 2>&1; then
    jawn-ops telegram notify --message "$1" || true
  fi
}

exec 9>"$LOCK"
if ! flock -n 9; then
  echo "around-nj refresh already running" >&2
  exit 0
fi

if [ ! -x "$PYTHON" ]; then
  echo "missing venv python at $PYTHON" >&2
  notify "Around New Jersey refresh failed: missing venv python at $PYTHON."
  exit 1
fi

SCRAPED="${ROOT}/drafts/scraped_headlines.json"
SNAPSHOT="${ROOT}/drafts/snapshot.html"

CREDITS_MARK="${ROOT}/logs/firecrawl-credits-out"
credits_known=0
if [ -f "$CREDITS_MARK" ]; then credits_known=1; fi
set +e
timeout 30m "$PYTHON" "${ROOT}/scripts/scrape_partner_homepages.py" --output "$SCRAPED"
scrape_status=$?
set -e
scrape_context=""
if [ "$scrape_status" -ne 0 ]; then
  scrape_context=" Partner scrape also failed (exit $scrape_status); partners without RSS are missing."
fi
# The scraper keeps this file while credits are out, so the notice goes once.
credits_notice=""
if [ "$credits_known" -eq 0 ] && [ -f "$CREDITS_MARK" ]; then
  credits_notice=" Firecrawl credits are used up; partner sites that need it are skipped until credits return."
fi
scrape_context="${scrape_context}${credits_notice}"
BUILD_ARGS=(--output "$SNAPSHOT")
if [ "$scrape_status" -eq 0 ] && [ -f "$SCRAPED" ]; then
  BUILD_ARGS+=(--scraped-json "$SCRAPED")
fi

set +e
"$PYTHON" "${ROOT}/scripts/build_around_nj_demo.py" "${BUILD_ARGS[@]}"
build_status=$?
set -e
if [ "$build_status" -ne 0 ]; then
  notify "Around New Jersey snapshot build failed on officejawn (exit $build_status).$scrape_context"
  exit "$build_status"
fi
if [ "$scrape_status" -ne 0 ]; then
  echo "scrape failed ($scrape_status); RSS snapshot still built" >&2
fi

if [ "${AROUND_NJ_PUBLISH:-0}" = "1" ]; then
  set +e
  "${ROOT}/scripts/publish_around_nj_snapshot.sh" "$SNAPSHOT"
  publish_status=$?
  set -e
  if [ "$publish_status" -ne 0 ]; then
    notify "Around New Jersey snapshot publish failed (exit $publish_status).$scrape_context"
    exit "$publish_status"
  fi
fi

# A total scrape failure drops partners without RSS feeds and needs repair.
# Wait for later stages so a build/publish failure is the single alert this run.
if [ "$scrape_status" -ne 0 ]; then
  notify "Around New Jersey partner scrape failed (exit $scrape_status). RSS snapshot still built. Check scraper configuration and source failures; partners without RSS are missing.$credits_notice"
elif [ -n "$credits_notice" ]; then
  notify "Around New Jersey:$credits_notice"
fi
