#!/usr/bin/env python3
"""Paired multi-harness / arm evaluation runner.

Supports unattended overnight sweeps with:
- Interleaved job scheduling across harnesses (`harness_jobs`)
- Append-only JSONL ledger (`--out foo.jsonl`) with flush + fsync per run
- Atomic JSON writes (`--out foo.json`)
- Companion Markdown report (`<out_stem>.md`)
- `--resume` skipping completed non-infra-skip `(task_id, harness, repeat)` cells
- `--smoke` fast 2-task end-to-end validation with safe defaults
- `--no-lease-extensions` hard wall-clock timeouts
- `--max-cost` per-task spend cap and `--max-total-cost` cohort stop-switch
- Clean `SIGINT`/`SIGTERM` shutdown letting active workers finish teardown
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import os
from pathlib import Path
import signal
import sys
import tempfile
import threading
import time
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lab.benchmarks.gate_fixtures import is_unmeasurable  # noqa: E402
from lab.benchmarks.task_loader import (  # noqa: E402
    TaskSpec,
    load_benchmark_tasks,
    load_task_from_dir,
)
from lab.benchmarks.task_sets import (  # noqa: E402
    is_canary,
    is_discriminating,
)
from lab.engine import mcp_isolation  # noqa: E402
from lab.engine.budget_policy import RunTelemetry  # noqa: E402
from lab.engine.drivers.agy_cli import AgyCliDriver  # noqa: E402
from lab.engine.drivers.blyte_native import BlyteNativeDriver  # noqa: E402
from lab.engine.drivers.claude_cli import ClaudeCliDriver  # noqa: E402
from lab.engine.governor import ConcurrencyGovernor  # noqa: E402
from lab.engine.harnesses import (  # noqa: E402
    BARE_ARM,
    build_harness,
    by_harness,
    harness_of,
    render_harness_comparison,
)
from lab.engine.plan_first import final_response, planning_task, with_plan  # noqa: E402
from lab.engine.reporter import (  # noqa: E402
    classify_failure_mode,
    generate_comparison_summary,
    is_infra_skip,
    render_failure_modes_table,
    render_failure_report,
    render_lift_report,
    render_markdown_report,
    render_summary_table,
)
from lab.engine.runner import AblationRunner, DEFAULT_MEM_LIMIT_GB  # noqa: E402
from lab.sandbox.answer_key import AnswerKeyGuard  # noqa: E402
from lab.sandbox.docker_manager import ImageTracker  # noqa: E402

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("blyte_eval.paired")

DEFAULT_TASKS = Path.home() / ".cache/agent-rules/frontier-eval/tasks"
SMOKE_TASK_NAMES: tuple[str, ...] = (
    "build-cython-ext",
    "katex-multicolumn-array-spans",
)
SMOKE_DEFAULT_BUDGET_SEC = 600.0
SMOKE_DEFAULT_MAX_COST_USD = 1.0
SMOKE_DEFAULT_REPEATS = 1

TIER1_NAMES: frozenset[str] = frozenset(
    {
        "anko-typed-variable-bindings",
        "fastapi-deprecation-response-headers",
        "httpx-multipart-response-parsing",
        "python-statemachine-state-data-scoping",
        "expr-try-catch-errors",
        "scc-bounded-memory-spilling",
        "arktype-json-schema-refs-dependencies",
        "meriyah-explicit-resource-declarations",
        "katex-multicolumn-array-spans",
    }
)


def harness_jobs(tasks: list[Any], drivers: list[Any], repeats: int) -> list[tuple[Any, str, int, int, Any]]:
    """Build interleaved harness jobs (A1 B1 A2 B2 ...) rather than blocked (A1..An B1..Bn)."""
    return [
        (task, BARE_ARM, rep, repeats, drv)
        for task in tasks
        for rep in range(1, repeats + 1)
        for drv in drivers
    ]


def select_smoke_tasks(tasks: list[TaskSpec]) -> list[TaskSpec]:
    """Select the 2 fast gradeable smoke tasks, falling back to the first 2 loaded tasks."""
    by_name = {t.name: t for t in tasks}
    by_tail = {t.id.split("/")[-1]: t for t in tasks}
    selected: list[TaskSpec] = []
    for name in SMOKE_TASK_NAMES:
        hit = by_name.get(name) or by_tail.get(name)
        if hit is not None and hit not in selected:
            selected.append(hit)
    if selected:
        return selected
    return tasks[:2]


def _telemetry_from_dict(data: dict[str, Any]) -> RunTelemetry:
    """Rehydrate a RunTelemetry record from a JSON/JSONL dictionary."""
    return RunTelemetry.from_dict(data)


def _cell_key_from_telemetry(
    tel: RunTelemetry,
    *,
    fallback_repeat: int = 1,
    harness_mode: bool = False,
) -> tuple[str, str, int]:
    """Return the `(task_id, label, repeat)` identity tuple for resume deduplication."""
    label = harness_of(tel) if harness_mode else (str(tel.extra.get("harness")) if tel.extra.get("harness") else tel.arm)
    rep_raw = tel.extra.get("repeat")
    rep = int(rep_raw) if isinstance(rep_raw, int) and not isinstance(rep_raw, bool) else fallback_repeat
    return (tel.task_id, label, rep)


def load_existing_results(path: Path) -> list[RunTelemetry]:
    """Load previously recorded RunTelemetry entries from a `.jsonl` or `.json` file."""
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if path.suffix.lower() == ".jsonl":
        records: list[RunTelemetry] = []
        for idx, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                raw = json.loads(stripped)
            except json.JSONDecodeError as e:
                logger.warning("Skipping corrupt JSONL line %d in %s: %s", idx, path, e)
                continue
            if isinstance(raw, dict):
                records.append(_telemetry_from_dict(raw))
        return records

    raw_json = json.loads(text)
    if not isinstance(raw_json, list):
        return []
    return [_telemetry_from_dict(item) for item in raw_json if isinstance(item, dict)]


def completed_resume_keys(
    existing: Iterable[RunTelemetry], *, harness_mode: bool = False
) -> set[tuple[str, str, int]]:
    """Return `(task_id, label, repeat)` keys for non-infra-skip runs that can be skipped on `--resume`."""
    seen_counts: dict[tuple[str, str], int] = {}
    keys: set[tuple[str, str, int]] = set()
    for tel in existing:
        if is_infra_skip(tel):
            continue
        label = harness_of(tel) if harness_mode else (str(tel.extra.get("harness")) if tel.extra.get("harness") else tel.arm)
        pair = (tel.task_id, label)
        seen_counts[pair] = seen_counts.get(pair, 0) + 1
        key = _cell_key_from_telemetry(
            tel, fallback_repeat=seen_counts[pair], harness_mode=harness_mode
        )
        keys.add(key)
    return keys


def append_jsonl_record(path: Path, tel: RunTelemetry) -> None:
    """Append one RunTelemetry JSON line and flush + fsync immediately."""
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(tel.to_dict(), default=str) + "\n"
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def write_json_atomic(path: Path, results: list[RunTelemetry]) -> None:
    """Write a JSON results list atomically via temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps([r.to_dict() for r in results], indent=2, default=str)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def write_companion_markdown(
    out_path: Path,
    results: list[RunTelemetry],
    *,
    harness_mode: bool,
    baseline_harness: str | None = None,
) -> Path:
    """Write `<out_stem>.md` alongside `--out` with comparison and failure-mode tables."""
    md_path = out_path.with_suffix(".md")
    md_path.parent.mkdir(parents=True, exist_ok=True)
    content = render_markdown_report(
        results,
        baseline=baseline_harness if harness_mode else None,
    )
    md_path.write_text(content + "\n", encoding="utf-8")
    return md_path


def format_attempt_log(
    tel: RunTelemetry,
    *,
    label: str,
    rep_tag: str = "",
    elapsed_sec: float = 0.0,
) -> str:
    """Format a single run completion line, distinguishing infra skips from task failures."""
    if is_infra_skip(tel):
        reason = tel.failure_reason or "infrastructure skip"
        if reason.startswith("infrastructure:"):
            reason = reason[len("infrastructure:") :].strip()
        return (
            f"[done] {tel.task_id} [{label}]{rep_tag} -> "
            f"skipped (infrastructure): {reason} ({elapsed_sec:.0f}s)"
        )
    mode = classify_failure_mode(tel)
    reason_part = f" reason={tel.failure_reason}" if tel.failure_reason else ""
    return (
        f"[done] {tel.task_id} [{label}]{rep_tag} -> "
        f"passed={tel.passed} mode={mode} (${tel.cost_usd:.3f}, "
        f"{elapsed_sec:.0f}s){reason_part}"
    )


def print_skip_summary(results: list[RunTelemetry], *, by_harness_label: bool = False) -> None:
    """Print an end-of-run summary of infrastructure skips by arm/harness and task."""
    skips = [r for r in results if is_infra_skip(r)]
    if not skips:
        return
    by_label: dict[str, list[RunTelemetry]] = {}
    for r in skips:
        lbl = harness_of(r) if by_harness_label else r.arm
        by_label.setdefault(lbl, []).append(r)

    print(f"\n## Infrastructure skips: {len(skips)} skipped (infrastructure)")
    for lbl in sorted(by_label):
        arm_skips = by_label[lbl]
        print(f"- {lbl}: {len(arm_skips)} skipped (infrastructure)")
        for r in arm_skips:
            print(f"  - {r.task_id}: {r.failure_reason or 'infrastructure skip'}")

    by_task: dict[str, list[RunTelemetry]] = {}
    for r in results:
        by_task.setdefault(r.task_id, []).append(r)
    for task_id in sorted(by_task):
        if all(is_infra_skip(r) for r in by_task[task_id]):
            print(f"Every attempt of task '{task_id}' was skipped (infrastructure)")


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for paired_run."""
    ap = argparse.ArgumentParser(description="Paired harness evaluation runner")
    ap.add_argument("--task", type=Path, help="Single task directory")
    ap.add_argument("--tasks", nargs="+", help="Specific task names or directories")
    ap.add_argument("--tasks-root", type=Path, default=DEFAULT_TASKS)
    ap.add_argument(
        "--only-with-verifier",
        action="store_true",
        help="Skip tasks that ship no held-out verifier",
    )
    ap.add_argument(
        "--arms",
        nargs="+",
        default=["vanilla"],
        help="Legacy arm name(s) (default: vanilla; use --harnesses for harness comparisons)",
    )
    ap.add_argument(
        "--driver",
        choices=["agy", "claude", "blyte"],
        default="agy",
        help="Worker runtime: agy, claude, or native blyte harness (default: agy)",
    )
    ap.add_argument(
        "--context",
        choices=["conversational", "folded"],
        default="folded",
        help="Native blyte driver only: context strategy (default: folded)",
    )
    ap.add_argument(
        "--harnesses",
        nargs="+",
        default=None,
        help="Harness comparison on bare instruction (e.g. --harnesses agy blyte[folded])",
    )
    ap.add_argument(
        "--model",
        default="gemini-3.8-flash-high",
        help="Model passed to drivers (default: gemini-3.8-flash-high)",
    )
    ap.add_argument(
        "--budget-sec",
        type=float,
        default=None,
        help="Per-task wall-clock budget in seconds (default: task timeout or 3600s)",
    )
    ap.add_argument(
        "--no-lease-extensions",
        action="store_true",
        default=None,
        help="Disable progress-earned lease extensions so --budget-sec is a hard timeout",
    )
    ap.add_argument(
        "--max-cost",
        type=float,
        default=None,
        metavar="USD",
        help="Spend cap in USD; cap is per process / task (worst case is N * cap across N tasks; use --max-total-cost for a cohort cap)",
    )
    ap.add_argument(
        "--max-total-cost",
        type=float,
        default=None,
        metavar="USD",
        help="Cohort spend stop-switch in USD; stops dispatching new jobs once reached",
    )
    ap.add_argument(
        "--repeats",
        type=int,
        default=None,
        help="Number of repetitions per task/harness (default: 1)",
    )
    ap.add_argument(
        "--concurrency",
        type=int,
        default=3,
        help="Max concurrent workers (default: 3)",
    )
    ap.add_argument(
        "--workspace-root",
        type=Path,
        default=Path("/tmp/blyte_eval_runs") / time.strftime("%Y%m%d-%H%M%S"),
    )
    ap.add_argument(
        "--tier1",
        action="store_true",
        help="Run the 9 Tier-1 Frontier software engineering tasks",
    )
    ap.add_argument(
        "--core",
        action="store_true",
        help="Run only discriminating gradeable core tasks (see lab/benchmarks/task_sets.py)",
    )
    ap.add_argument(
        "--canary",
        action="store_true",
        help="Run the fast Tri-Language SWE-Canary slice",
    )
    ap.add_argument(
        "--smoke",
        action="store_true",
        help="Run a fast 2-task end-to-end smoke check with safe defaults (600s, $1 cap, 1 repeat, no lease extensions)",
    )
    ap.add_argument(
        "--out",
        type=Path,
        help="Write results to .jsonl (append-only) or .json (atomic) plus companion .md report",
    )
    ap.add_argument(
        "--resume",
        action="store_true",
        help="Skip non-infra-skip (task_id, harness, repeat) cells already present in --out",
    )
    ap.add_argument(
        "--plan-only",
        type=Path,
        default=None,
        metavar="FILE",
        help="Run one planning pass on the selected task and write the plan to FILE",
    )
    ap.add_argument(
        "--plan-parallel",
        action="store_true",
        help="With --plan-only, instruct the planner to design independent parallel subtasks",
    )
    ap.add_argument(
        "--plan-from",
        type=Path,
        default=None,
        metavar="FILE",
        help="Inject a saved plan from FILE into the task instruction",
    )
    ap.add_argument(
        "--keep-workspaces",
        action="store_true",
        help="Preserve per-run host workspace directories after completion",
    )
    ap.add_argument(
        "--keep-images",
        action="store_true",
        help="Do not prune pulled task Docker images after runs finish",
    )
    ap.add_argument(
        "--keep-mcp",
        action="store_true",
        help="Leave user MCP servers enabled instead of stripping them during the run",
    )
    return ap


def resolve_effective_args(args: argparse.Namespace) -> argparse.Namespace:
    """Apply default values, including `--smoke` defaults when not explicitly overridden."""
    if args.smoke:
        if args.repeats is None:
            args.repeats = SMOKE_DEFAULT_REPEATS
        if args.budget_sec is None:
            args.budget_sec = SMOKE_DEFAULT_BUDGET_SEC
        if args.max_cost is None:
            args.max_cost = SMOKE_DEFAULT_MAX_COST_USD
        if args.no_lease_extensions is None:
            args.no_lease_extensions = True
    else:
        if args.repeats is None:
            args.repeats = 1
        if args.no_lease_extensions is None:
            args.no_lease_extensions = False
    return args


def _resolve_tasks(args: argparse.Namespace) -> list[TaskSpec]:
    if args.task:
        tasks = [load_task_from_dir(args.task)]
    elif args.tasks:
        tasks = []
        for item in args.tasks:
            p = Path(item)
            if not p.is_dir():
                candidate = args.tasks_root / item
                if candidate.is_dir():
                    p = candidate
                else:
                    basename = item.split("/")[-1]
                    if (args.tasks_root / basename).is_dir():
                        p = args.tasks_root / basename
            tasks.append(load_task_from_dir(p))
    else:
        tasks = load_benchmark_tasks(args.tasks_root)

    if args.tier1:
        tasks = [t for t in tasks if t.name in TIER1_NAMES or t.id.split("/")[-1] in TIER1_NAMES]
    if args.core:
        before = len(tasks)
        tasks = [t for t in tasks if is_discriminating(t.name)]
        logger.info("Core set: %d of %d tasks.", len(tasks), before)
    if args.canary:
        before = len(tasks)
        tasks = [t for t in tasks if is_canary(t.name) or is_canary(t.id.split("/")[-1])]
        logger.info(
            "Canary slice: %d of %d tasks (%s).",
            len(tasks),
            before,
            ", ".join(t.name for t in tasks),
        )
    if args.smoke:
        before = len(tasks)
        tasks = select_smoke_tasks(tasks)
        logger.info(
            "Smoke slice: %d of %d tasks (%s).",
            len(tasks),
            before,
            ", ".join(t.name for t in tasks),
        )
    if args.only_with_verifier:
        tasks = [t for t in tasks if t.tests_dir]
    return tasks


def export_max_cost(max_cost: float | None) -> None:
    """Export BLYTE_EVAL_MAX_COST for the whole run if set."""
    if max_cost is not None:
        if max_cost <= 0:
            raise ValueError("--max-cost must be positive")
        os.environ["BLYTE_EVAL_MAX_COST"] = str(max_cost)


def main() -> int:
    """CLI entrypoint."""
    ap = build_parser()
    args = resolve_effective_args(ap.parse_args())

    if args.max_cost is not None:
        if args.max_cost <= 0:
            ap.error("--max-cost must be positive")
        export_max_cost(args.max_cost)
    if args.max_total_cost is not None and args.max_total_cost <= 0:
        ap.error("--max-total-cost must be positive")
    if args.repeats < 1:
        ap.error("--repeats must be >= 1")

    keep = mcp_isolation.servers_to_keep(harness_mode=bool(args.harnesses))
    with mcp_isolation.stripped_mcp_servers(keep=keep, enabled=not args.keep_mcp) as stripped:
        if stripped:
            logger.info("MCP servers stripped for this run: %s", ", ".join(stripped))
        return _run(args)


def _run(args: argparse.Namespace) -> int:
    args = resolve_effective_args(args)
    if args.max_cost is not None:
        export_max_cost(args.max_cost)

    AnswerKeyGuard().restore_all()

    tasks = _resolve_tasks(args)
    ungradeable = [(t.name, is_unmeasurable(t.name)) for t in tasks if is_unmeasurable(t.name)]
    if ungradeable:
        logger.warning(
            "%d selected task(s) cannot be graded and will score zero for every harness:",
            len(ungradeable),
        )
        for name, reason in ungradeable:
            logger.warning("    %s -- %s", name, reason)

    if args.plan_only:
        if len(tasks) != 1 or not args.harnesses or len(args.harnesses) != 1:
            logger.error(
                "--plan-only requires exactly one task and exactly one --harnesses entry"
            )
            return 2

    if args.plan_from:
        if len(tasks) != 1:
            logger.error("--plan-from requires exactly one task")
            return 2
        try:
            plan_text = args.plan_from.read_text(encoding="utf-8")
        except OSError as e:
            logger.error("Could not read plan from %s: %s", args.plan_from, e)
            return 2
        tasks = [with_plan(tasks[0], plan_text)]

    if not tasks:
        logger.error("No tasks selected")
        return 1

    drivers: list[Any] = []
    if args.harnesses:
        if args.driver != "agy" or args.context != "folded":
            logger.error(
                "--harnesses spells each harness's settings in its name "
                "(e.g. blyte[conversational]); do not combine it with --driver or --context."
            )
            return 1
        report_dir = (
            args.out.with_suffix(".native_reports")
            if args.out
            else args.workspace_root / "native_reports"
        )
        drivers = [build_harness(s, args.model, report_dir) for s in args.harnesses]
        driver = drivers[0]
    elif args.driver == "claude":
        model = (
            args.model
            if args.model != "gemini-3.8-flash-high"
            else "claude-3-7-sonnet-20250219"
        )
        driver = ClaudeCliDriver(model=model)
    elif args.driver == "blyte":
        report_dir = (
            args.out.with_suffix(".native_reports")
            if args.out
            else args.workspace_root / "native_reports"
        )
        driver = BlyteNativeDriver(
            model=args.model,
            context=args.context,
            report_dir=report_dir,
        )
        logger.info(
            "Native blyte driver: bin=%s (sha256 %s, copied from %s), context=%s, reports -> %s",
            driver.blyte_bin,
            driver.blyte_bin_sha256[:12],
            driver.blyte_bin_source,
            args.context,
            report_dir,
        )
    else:
        driver = AgyCliDriver(model=args.model)

    declared_gb = [t.memory_mb / 1024 for t in tasks if getattr(t, "memory_mb", None)]
    ram_per_worker = float(
        os.environ.get("BLYTE_EVAL_RAM_PER_WORKER_GB")
        or (max(declared_gb) if declared_gb else DEFAULT_MEM_LIMIT_GB)
    )
    governor = (
        ConcurrencyGovernor(
            cpus_per_worker=float(os.environ.get("BLYTE_EVAL_CPUS_PER_WORKER", "1.0")),
            ram_gb_per_worker=ram_per_worker,
            ram_headroom_gb=float(os.environ.get("BLYTE_EVAL_RAM_HEADROOM_GB", "4.0")),
        )
        if args.concurrency > 1
        else None
    )
    if governor is not None:
        ceiling = governor.calculate_max_concurrency()
        if args.concurrency > ceiling:
            logger.error(
                "--concurrency %d exceeds the governor's ceiling of %d for these tasks. "
                "Re-run with --concurrency %d or fewer.",
                args.concurrency,
                ceiling,
                ceiling,
            )
            return 1

    lease_extension_sec = 0.0 if args.no_lease_extensions else 900.0
    runner = AblationRunner(
        workspace_root=args.workspace_root,
        default_driver=driver,
        governor=governor,
        run_stamp=args.workspace_root.name,
        keep_workspaces=args.keep_workspaces,
    )

    runner.docker_manager.warn_old_containers()
    image_tracker = ImageTracker(
        docker_manager=runner.docker_manager,
        keep_images=args.keep_images,
    )
    image_tracker.record_initial_images()

    if args.plan_only:
        ptask = planning_task(tasks[0], parallel=args.plan_parallel)
        task_budget = args.budget_sec or ptask.agent_timeout_sec or 3600.0
        started = time.monotonic()
        image_tracker.register_job(ptask.docker_image)
        try:
            tel = runner.run_task(
                task_id=ptask.id,
                arm=BARE_ARM,
                image=ptask.docker_image,
                base_budget_sec=task_budget,
                lease_extension_sec=lease_extension_sec,
                task_spec=ptask,
                driver=driver,
                max_cost_usd=args.max_cost,
            )
        finally:
            image_tracker.job_finished(ptask.docker_image)
        logger.info("Planning run: cost=$%.4f %.0fs", tel.cost_usd, time.monotonic() - started)
        logs_dir = Path(tel.extra["logs_dir"]) if tel.extra and "logs_dir" in tel.extra else None
        plan = final_response(logs_dir) if logs_dir is not None else None
        if plan is None:
            logger.error("Planning run produced no plan in %s", logs_dir)
            return 1
        args.plan_only.parent.mkdir(parents=True, exist_ok=True)
        args.plan_only.write_text(plan, encoding="utf-8")
        logger.info("Plan written to %s", args.plan_only)
        return 0

    parsed_arms: list[tuple[str, int]] = []
    for arm_spec in args.arms:
        if ":" in arm_spec:
            arm_name, _, reps_str = arm_spec.partition(":")
            parsed_arms.append((arm_name.strip(), int(reps_str)))
        else:
            parsed_arms.append((arm_spec.strip(), args.repeats))

    harness_mode = bool(drivers)
    all_jobs: list[tuple[TaskSpec, str, int, int, Any]] = []
    if harness_mode:
        all_jobs = harness_jobs(tasks, drivers, args.repeats)
    else:
        for task in tasks:
            for arm, reps in parsed_arms:
                for rep in range(1, reps + 1):
                    all_jobs.append((task, arm, rep, reps, driver))

    existing_results: list[RunTelemetry] = []
    skip_keys: set[tuple[str, str, int]] = set()
    if args.resume and args.out is not None and args.out.is_file():
        existing_results = load_existing_results(args.out)
        skip_keys = completed_resume_keys(existing_results, harness_mode=harness_mode)
        logger.info(
            "Resume loaded %d prior record(s) from %s (%d completed cell(s) will be skipped).",
            len(existing_results),
            args.out,
            len(skip_keys),
        )

    pending_jobs: list[tuple[TaskSpec, str, int, int, Any]] = []
    for job in all_jobs:
        task, arm, rep, total_reps, drv = job
        label = drv.harness_name if arm == BARE_ARM else arm
        if (task.id, label, rep) in skip_keys:
            continue
        pending_jobs.append(job)

    image_tracker.register_jobs(pending_jobs)

    budget_label = f"{args.budget_sec:.0f}s" if args.budget_sec else "task-default"
    arms_label = (
        f"{BARE_ARM} x " + ", ".join(d.harness_name for d in drivers)
        if harness_mode
        else ", ".join(f"{a}:{r}" if r > 1 else a for a, r in parsed_arms)
    )
    logger.info("=" * 78)
    logger.info(
        "Harness=%s  model=%s  tasks=%d  arms=%s  concurrency=%d  jobs=%d (skipped=%d)",
        driver.harness_name,
        args.model,
        len(tasks),
        arms_label,
        args.concurrency,
        len(pending_jobs),
        len(all_jobs) - len(pending_jobs),
    )
    logger.info(
        "Budget=%s  lease_ext=%.0fs  max_cost=%s  max_total_cost=%s  workspaces=%s",
        budget_label,
        lease_extension_sec,
        f"${args.max_cost:.2f}" if args.max_cost is not None else "none",
        f"${args.max_total_cost:.2f}" if args.max_total_cost is not None else "none",
        args.workspace_root,
    )
    logger.info("=" * 78)

    results: list[RunTelemetry] = list(existing_results)
    cumulative_cost = sum(r.cost_usd for r in existing_results)
    stop_event = threading.Event()
    io_lock = threading.Lock()
    is_jsonl = args.out is not None and args.out.suffix.lower() == ".jsonl"

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    in_main_thread = threading.current_thread() is threading.main_thread()

    def _handle_stop_signal(signum: int, _frame: Any) -> None:
        if not stop_event.is_set():
            logger.warning(
                "Received signal %d: stopping new job dispatch; waiting for active workers to finish cleanly.",
                signum,
            )
            stop_event.set()

    if in_main_thread:
        signal.signal(signal.SIGINT, _handle_stop_signal)
        signal.signal(signal.SIGTERM, _handle_stop_signal)

    def _record_result(tel: RunTelemetry) -> None:
        nonlocal cumulative_cost
        with io_lock:
            results.append(tel)
            cumulative_cost += float(tel.cost_usd)
            if args.out is not None:
                if is_jsonl:
                    append_jsonl_record(args.out, tel)
                else:
                    write_json_atomic(args.out, results)
            if (
                args.max_total_cost is not None
                and cumulative_cost >= args.max_total_cost
                and not stop_event.is_set()
            ):
                logger.warning(
                    "Cohort spend $%.2f reached --max-total-cost $%.2f; stopping new job dispatch.",
                    cumulative_cost,
                    args.max_total_cost,
                )
                stop_event.set()

    def _execute_job(t: TaskSpec, a: str, r: int, total_reps: int, drv: Any) -> RunTelemetry:
        rep_tag = f" [run {r}/{total_reps}]" if total_reps > 1 else ""
        label = drv.harness_name if a == BARE_ARM else a
        task_budget = args.budget_sec or t.agent_timeout_sec or 3600.0
        logger.info("-> %s [%s]%s (budget: %.0fs)", t.name, label, rep_tag, task_budget)
        started = time.monotonic()
        try:
            tel = runner.run_task(
                task_id=t.id,
                arm=a,
                image=t.docker_image,
                base_budget_sec=task_budget,
                lease_extension_sec=lease_extension_sec,
                task_spec=t,
                driver=drv,
                max_cost_usd=args.max_cost,
            )
            tel.extra["repeat"] = r
            if harness_mode:
                tel.extra.setdefault("harness", label)
            logger.info(
                "%s",
                format_attempt_log(
                    tel,
                    label=label,
                    rep_tag=rep_tag,
                    elapsed_sec=time.monotonic() - started,
                ),
            )
            _record_result(tel)
            return tel
        finally:
            image_tracker.job_finished(t.docker_image)

    try:
        if args.max_total_cost is not None and cumulative_cost >= args.max_total_cost:
            logger.warning(
                "Prior spend $%.2f already meets --max-total-cost $%.2f; no new jobs will run.",
                cumulative_cost,
                args.max_total_cost,
            )
            stop_event.set()

        if args.concurrency > 1 and pending_jobs:
            job_iter = iter(pending_jobs)
            in_flight: set[concurrent.futures.Future[RunTelemetry]] = set()
            with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                while len(in_flight) < args.concurrency and not stop_event.is_set():
                    try:
                        job = next(job_iter)
                    except StopIteration:
                        break
                    in_flight.add(pool.submit(_execute_job, *job))

                while in_flight:
                    done, in_flight = concurrent.futures.wait(
                        in_flight,
                        return_when=concurrent.futures.FIRST_COMPLETED,
                    )
                    for fut in done:
                        fut.result()
                    while len(in_flight) < args.concurrency and not stop_event.is_set():
                        try:
                            job = next(job_iter)
                        except StopIteration:
                            break
                        in_flight.add(pool.submit(_execute_job, *job))
        else:
            for job in pending_jobs:
                if stop_event.is_set():
                    break
                _execute_job(*job)
    finally:
        if in_main_thread:
            signal.signal(signal.SIGINT, prev_sigint)
            signal.signal(signal.SIGTERM, prev_sigterm)

    grouped = by_harness(results) if harness_mode else results
    baseline_harness = drivers[0].harness_name if harness_mode else None

    print()
    print(render_summary_table(generate_comparison_summary(grouped)))
    print()
    if harness_mode and baseline_harness is not None:
        print(render_harness_comparison(results, baseline=baseline_harness))
    else:
        print(render_lift_report(results))
    print()
    print(render_failure_modes_table(grouped))
    print_skip_summary(results, by_harness_label=harness_mode)
    failure_report = render_failure_report(grouped)
    if failure_report:
        print("\n" + failure_report)

    if args.out is not None:
        if not is_jsonl:
            write_json_atomic(args.out, results)
        md_path = write_companion_markdown(
            args.out,
            results,
            harness_mode=harness_mode,
            baseline_harness=baseline_harness,
        )
        print(f"\nResults written to {args.out}")
        print(f"Report written to {md_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
