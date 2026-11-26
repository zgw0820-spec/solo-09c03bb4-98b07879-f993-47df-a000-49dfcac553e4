#!/usr/bin/env bash
# 采集插件 CI 自检：令牌协议单测 → Web 取消端到端 → 真实 make 演练（含取消）。
set -euo pipefail
cd "$(dirname "$0")"

echo "== [1/3] batchcc token protocol + cancellation unit tests =="
python3 tests/test_batchcc.py

echo
echo "== [2/3] web drill cancel end-to-end (Flask test client + real make) =="
python3 tests/test_web_cancel.py

echo
echo "== [3/3] real GNU Make drill (-j2/-j4 x ok/fail + SIGTERM cancel) =="
python3 tests/drill.py
