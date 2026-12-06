# blyte-eval

An independent evaluation lab for comparing coding-agent harnesses head-to-head on real open-source repositories.

The question it answers: holding the model, the task, and the sealed grader fixed, what does the harness change? It pairs harnesses such as [blyte](https://github.com/climate-x-org/blyte), `agy`, and `claude` on identical repository tasks and scores only the final patch against held-out maintainer test suites.

Historical control-plane / bolt-on era results (`superstate_mcp`, `superstate_daemon`, etc., pre-2026-09-25) are preserved in `results/`, `FINDINGS.md`, `EXPERIMENTS.md`, `docs/archive/`, and `scripts/archive/`.

## What is measured

Runs are paired and interleaved (A1, B1, A2, B2, ...) so API drift over a session is never charged to a single harness.

* **Pass rate & paired lift**: per-task wins, losses, and ties against the baseline harness (first in `--harnesses`), excluding `infra_skip` and `void` runs.
* **Test pass fractions**: fail-to-pass and pass-to-pass fractions from the held-out verifier.
* **Cost & latency**: 4-bucket token pricing (`lab/engine/pricing.py`), total USD, cost per passed task, total wall time, and **median wall time**.
* **Failure-mode taxonomy**: every run is classified into `passed`, `test_failed`, `timeout`, `cost_capped`, `agent_error`, `patch_error`, `void`, or `infra_skip`.
* **Provenance**: harness spec, model, binary version/build, MCP isolation status, and sandbox contract.

## Sealed grading & anti-cheating invariants

See [docs/EVALUATION-PHILOSOPHY.md](docs/EVALUATION-PHILOSOPHY.md).

1. **Zero policy in adapters**: the task instruction passes through unmodified via `bare`/`vanilla`, and pre-existing guidance files (`AGENTS.md`, `CLAUDE.md`, `.pi/`, `.opencode/`, `opencode.json`, etc.) are stripped from the workspace before the agent runs.
2. **No leaked answer keys**: the task's `tests/` directory is sealed (`chmod 000`) while the agent runs and never enters the agent container.
3. **Fresh verifier container**: `model.patch` is applied to a pristine checkout in a separate verifier container with the task's `verifier_network_mode` and `verifier_timeout_sec`; the verifier image is removed immediately afterward.

## Quick start

```bash
uv sync

# Lint + typecheck
make lint

# Unit test suite
make test

# Docker integration tests
make integration
```

### Smoke-test harnesses before a full sweep

```bash
uv run python scripts/paired_run.py \
    --smoke \
    --harnesses agy "blyte[folded]" \
    --model gemini-4-neon \
    --out results/smoke.jsonl
```

`--smoke` runs 2 fast gradeable tasks (`build-cython-ext`, `katex-multicolumn-array-spans`) with 1 repeat, a 600s hard timeout, `$1.00` per-task cap, and `--no-lease-extensions`.

### Unattended multi-harness benchmark

```bash
uv run python scripts/paired_run.py \
    --core \
    --harnesses agy "blyte[folded]" \
    --model gemini-4-neon \
    --repeats 3 \
    --budget-sec 1800 \
    --no-lease-extensions \
    --max-cost 5.0 \
    --max-total-cost 100.0 \
    --out results/core_neon.jsonl \
    --resume
```

* Writing to `.jsonl` appends and `fsync`s each completed run immediately; `--resume` skips already-completed non-`infra_skip` cells and merges them into the final report.
* A companion Markdown comparison report (`<out_stem>.md`) is written alongside `--out`.
* `scripts/run_canary.sh` runs the 3-task tri-language canary slice (`MODEL=...` overrides the default model).

## Layout

```text
lab/
├── benchmarks/
│   ├── task_loader.py          # task.toml / instruction.md loader & sandbox contract
│   ├── task_sets.py            # SWE_CORE_TASKS and CANARY_TASKS
│   └── gate_fixtures.py        # sealed-grader detection & UNMEASURABLE_TASKS
├── engine/
│   ├── adapters/               # bare/vanilla pass-through adapter
│   ├── drivers/                # agy, blyte native, blyte-pair, claude drivers
│   ├── pricing.py              # shared 4-bucket model pricing (incl. gemini-4-neon)
│   ├── harnesses.py            # harness spec parser & paired comparison
│   ├── runner.py               # concurrent cohort execution, budgets, disk checks
│   ├── verifier.py             # held-out container verifier
│   ├── extractor.py            # patch extraction & sealed grading
│   ├── trace.py                # run.json, transcripts, milestone records
│   └── reporter.py             # failure taxonomy, median wall time & Markdown reports
└── sandbox/                    # Docker lifecycle, workspace seeding, answer-key sealing
scripts/
├── paired_run.py               # primary multi-harness CLI runner
├── run_canary.sh               # 3-task canary launcher
├── experiments.py              # experiment ledger helper
└── archive/                    # historical bolt-on analysis scripts
```
