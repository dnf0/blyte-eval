#!/bin/bash
set -euo pipefail

cd "$(dirname "$0")/.."

if [ $# -eq 0 ]; then
  HARNESSES=(agy "blyte[folded]")
elif [ $# -eq 1 ]; then
  # shellcheck disable=SC2206
  HARNESSES=($1)
else
  HARNESSES=("$@")
fi

MODEL="${MODEL:-gemini-3.8-flash-high}"
STAMP=$(date +"%Y%m%d_%H%M%S")
OUT_FILE="results/canary_${STAMP}.jsonl"

echo "Starting SWE-Canary evaluation on 3 tri-language repository tasks (build-cython-ext, scc-bounded-memory-spilling, katex-multicolumn-array-spans)"
echo "Harnesses: ${HARNESSES[*]}"
echo "Governor concurrency limit: 2"
echo "Model: ${MODEL}"
echo "Output: ${OUT_FILE}"

.venv/bin/python scripts/paired_run.py \
  --harnesses "${HARNESSES[@]}" \
  --canary \
  --model "${MODEL}" \
  --concurrency 2 \
  --out "${OUT_FILE}"
