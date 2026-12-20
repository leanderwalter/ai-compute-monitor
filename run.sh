#!/bin/bash
# Daily: collect all sources, rebuild dashboard, copy to the Drive folder.
set -u
cd "$(dirname "$0")"
LOG=data/run.log
{
  echo "== $(date -Is)"
  for m in openrouter gpu dram; do timeout 600 python3 -m collect.$m || echo "collector $m failed"; done
  python3 build.py && cp site/index.html "$HOME/hpi/Personal/AI Tracking/dashboard.html"
  find data/raw -mindepth 1 -maxdepth 1 -type d -mtime +60 -exec rm -rf {} +   # keep 60 days of raw snapshots
} >>"$LOG" 2>&1
