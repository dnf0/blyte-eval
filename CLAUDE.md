# Working in blyte-eval

`blyte-eval` is an independent evaluation harness for comparing coding-agent harnesses head-to-head on real open-source repositories with identical tasks, models, and sealed held-out grading.

> Historical bolt-on / control-plane findings from the `superstate` era (pre-2026-09-25) are archived in [FINDINGS.md](FINDINGS.md) and [EXPERIMENTS.md](EXPERIMENTS.md). Do not extrapolate legacy bolt-on arm numbers to current native harness comparisons.

## Core Rules

* **Verify what produced a number before reporting it.** Always inspect the results file and the code at that commit before quoting pass rates, cost, or latency.
* **Do not propose a paid benchmark run without naming the decision that changes on its outcome.**
* **Zero Policy in Evaluation Adapters (The Referee Rule).** `blyte-eval` is an impartial referee. Every harness runs through the `bare` pass-through adapter: the task instruction is unmodified, pre-existing workspace guidance files (`AGENTS.md`, `CLAUDE.md`, `.pi/`, `.opencode/`, `opencode.json`, etc.) are stripped before execution, and no synthetic gates or prompt contracts are injected.
* **Sealed Grading Only.** Held-out `tests/` directories are sealed (chmod 000 on host) during agent execution and graded in a fresh verifier container against only the collected `model.patch`. Never grade an agent against tests it wrote itself.

## Terminology

| Term | Means | Where |
|---|---|---|
| **harness** | Complete coding-agent runtime under test (e.g., `agy`, `blyte[folded]`, `blyte-pair`, `claude`) | `lab/engine/harnesses.py`, `lab/engine/drivers/` |
| **adapter** | Pass-through execution wrapper (`vanilla` / `bare`) that runs turns, budget enforcement, and telemetry collection | `lab/engine/adapters/` |
| **sealed grader** | Held-out test suite at container-root `/tests/` executed in a clean verifier container | `lab/engine/verifier.py`, `lab/engine/extractor.py` |
| **infra_skip** | Infrastructure failure (Docker/image build failure, verifier crash) excluded from pass-rate denominators | `lab/engine/reporter.py`, `lab/engine/harnesses.py` |

## Active Harnesses

Specify harnesses via `--harnesses` on `scripts/paired_run.py`. The first harness is the paired baseline:

| Harness Spec | Driver | Notes |
|---|---|---|
| `agy` | `AgyCliDriver` | Google Antigravity CLI (`agy`) with `--output-format stream-json`, `--disable-slash-commands`, plain `docker exec` container bridge |
| `blyte[folded]` | `BlyteNativeDriver` | Native `blyte` binary (`BLYTE_BIN` -> `PATH` -> `~/repos/blyte/target/{release,debug}/blyte`); supports options like `folded`, `conversational`, `tdd`, `review`, `offload`, `fold-budget-16k` |
| `blyte-pair` / `blyte-pair[...]` | `BlytePairDriver` | Conversational `blyte --converse` orchestrator mode |
| `claude` | `ClaudeCliDriver` | Claude Code CLI |

## Pricing & Models

Pricing lives in `lab/engine/pricing.py` (4-bucket model: fresh input, output, cached input, reasoning/thought tokens). Provider prefixes (`vertex/`, `google/`, `google-vertex/`) and effort suffixes (`-low`, `-medium`, `-high`, `-xhigh`, `-max`) are normalized via `base_model_name()`. Default target model for fresh benchmarks is `gemini-4-neon` (`$3.00 / $15.00 / $0.15` per MTok).

## Running Benchmarks Safely

Before an overnight cohort, verify all target harnesses end-to-end with `--smoke` (2 fast gradeable tasks, 1 repeat, 600s hard timeout, `$1.00` per-task cap, no lease extensions):

```bash
uv run python scripts/paired_run.py \
    --smoke \
    --harnesses agy "blyte[folded]" \
    --model gemini-4-neon \
    --out results/smoke.jsonl
```

For unattended multi-harness sweeps:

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
    --out results/core_run.jsonl \
    --resume
```

Key unattended runner capabilities:
* **Append-only JSONL ledger (`.jsonl`)**: Every completed run is serialized, flushed, and `fsync`ed immediately; `.json` output writes atomically via temp file + `os.replace`.
* **`--resume`**: Loads completed non-`infra_skip` `(task_id, harness, repeat)` cells from `--out`, skips them, and merges them into the final report.
* **Companion Markdown report**: Automatically writes `<out_stem>.md` alongside `--out` with pass rate, median wall time, total USD, cost per passed task, paired gained/lost tasks vs baseline, and failure-mode breakdown (`passed`, `test_failed`, `timeout`, `cost_capped`, `agent_error`, `patch_error`, `void`, `infra_skip`).
* **Hard spend & wall-clock limits**: `--no-lease-extensions` disables git-commit lease extensions; `--max-cost` is enforced both mid-stream in drivers and at adapter turn boundaries; `--max-total-cost` stops dispatching new cohort cells once cumulative spend hits the cap.
* **Graceful `SIGINT`/`SIGTERM`**: Stops dispatching new work and allows active workers to finish teardown and flush the ledger cleanly.
* **MCP isolation**: Strips ambient `~/.gemini/config/mcp_config.json` servers via atomic rename (`.json.blyte-eval-stash`, also self-healing legacy `.json.superstate-eval-stash`).

## Task Suites

* **`--smoke`**: 2 fast gradeable tasks (`build-cython-ext`, `katex-multicolumn-array-spans`, or first 2 loaded tasks under a custom `--tasks-root`).
* **`--canary`** (`scripts/run_canary.sh`): 3 tri-language repositories (`build-cython-ext`, `scc-bounded-memory-spilling`, `katex-multicolumn-array-spans`). Override model with `MODEL=...`.
* **`--core`**: 9 canonical open-source SWE repositories (`SWE_CORE_TASKS`), all shipping held-out verifiers at `/tests/`.

## Verification & Development Workflow

* Never run live/paid benchmark scripts (`scripts/paired_run.py`, `scripts/run_canary.sh`) during routine development or automated testing.
* Never prune host Docker images/volumes unless explicitly requested (`make clean-docker`).
* Do not edit `[project].dependencies` without updating `uv.lock` (`UV_FROZEN=1` is enforced in CI and gates).
* Before committing, run:

```bash
make lint && make test
```
