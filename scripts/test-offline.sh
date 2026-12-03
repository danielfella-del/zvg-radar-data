#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
if [[ -n "${PYTHON_BIN:-}" ]]; then
  zvg_python="$PYTHON_BIN"
elif [[ -x .venv/bin/python ]]; then
  zvg_python=".venv/bin/python"
else
  zvg_python="python3"
fi
"$zvg_python" -m compileall -q collector tests .github/scripts
for zvg_test in \
  tests/test_publication_policy.py \
  tests/test_parser.py \
  tests/test_market_value_total.py \
  tests/test_detail_parser.py \
  tests/test_detail_queue.py \
  tests/test_document_backfill.py \
  tests/test_state_coverage.py \
  tests/test_bw_structured.py \
  tests/test_sh_official.py \
  tests/test_sh_merge.py \
  tests/test_official_notice_parsers.py \
  tests/test_report_photo_queue.py \
  tests/test_sync_client.py \
  tests/test_private_runtime.py
do
  "$zvg_python" "$zvg_test"
done
