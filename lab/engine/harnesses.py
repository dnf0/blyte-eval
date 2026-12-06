"""Harness-vs-harness comparison on bare tasks, shared model, and sealed graders.

Every harness runs through the `bare` pass-through arm: the task instruction untouched,
guidance files stripped, no gate from the evaluation. Anything a harness does beyond that
(its loop, context strategy, fold budget, or implementer offload) is part of the harness
and spelled out in its spec, e.g. `blyte[folded]` or `blyte[conversational,fold-budget-16k]`.
`superstate[...]` is accepted as a compatibility alias for `blyte[...]`.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import re
import statistics
from typing import Any, Dict, List, Optional

from lab.engine.budget_policy import RunTelemetry
from lab.engine.reporter import is_infra_skip, is_void_run

BARE_ARM = "bare"

_SPEC_RE = re.compile(
    r"^(?P<name>[a-z+]+)(?:\[(?P<opts>[a-zA-Z0-9,._/-]*)\]|:(?P<opts_colon>[a-zA-Z0-9,._/-]*))?$"
)
_BLYTE_CONTEXTS = ("conversational", "folded")
_BLYTE_OPTIONS = _BLYTE_CONTEXTS + ()
_FOLD_BUDGET_RE = re.compile(r"fold-budget-(\d+)k")


class HarnessSpecError(ValueError):
    """A harness spec that cannot be turned into a valid measurement."""


def parse_harness_spec(spec: str) -> tuple[str, list[str]]:
    """Split `blyte[conversational,fold-budget-16k]` into `("blyte", ["conversational", "fold-budget-16k"])`."""
    m = _SPEC_RE.match(spec.strip())
    if not m:
        raise HarnessSpecError(
            f"not a harness spec: {spec!r} (expected e.g. agy, blyte[folded], blyte[conversational,fold-budget-16k])"
        )
    name = m.group("name")
    if name == "superstate":
        name = "blyte"
    opts_raw = m.group("opts") or m.group("opts_colon") or ""
    opts = [o for o in opts_raw.split(",") if o]
    if name in ("agy", "claude", "codex", "pi", "dsh"):
        if opts:
            raise HarnessSpecError(f"{name} takes no options, got {opts}")
        return name, opts
    if name in ("claude+blyte", "codex+blyte", "blyte+blyte"):
        if len(opts) != 1:
            raise HarnessSpecError(
                f"{name} requires exactly one implementer model option, got {opts}"
            )
        return name, opts
    if name == "blyte":
        unknown = [o for o in opts if o not in _BLYTE_OPTIONS and not _FOLD_BUDGET_RE.fullmatch(o)]
        if unknown:
            raise HarnessSpecError(
                f"unknown blyte option(s) {unknown}; known: {list(_BLYTE_OPTIONS)}"
            )
        contexts = [o for o in opts if o in _BLYTE_CONTEXTS]
        if len(contexts) > 1:
            raise HarnessSpecError(
                f"choose one context, got {contexts}; one of {list(_BLYTE_CONTEXTS)}"
            )
        budgets = [o for o in opts if _FOLD_BUDGET_RE.fullmatch(o)]
        if len(budgets) > 1:
            raise HarnessSpecError(f"choose one fold budget, got {budgets}")
        return name, opts
    raise HarnessSpecError(
        f"unknown harness {name!r}; known: agy, claude, claude+blyte, codex, codex+blyte, blyte+blyte, blyte (alias: superstate), pi, dsh"
    )


def build_harness(
    spec: str,
    model: str,
    report_dir: Optional[Path] = None,
) -> Any:
    """The driver for one harness spec. Every harness gets the same model string."""
    name, opts = parse_harness_spec(spec)
    if name == "agy":
        from lab.engine.drivers.agy_cli import AgyCliDriver

        return AgyCliDriver(model=model)
    if name == "claude":
        if model.startswith("gemini"):
            raise HarnessSpecError(
                f"claude needs a Claude model, got {model!r}; compare it in a separate run "
                "with --model claude-…, since harnesses in one run share a model"
            )
        from lab.engine.drivers.claude_cli import ClaudeCliDriver

        return ClaudeCliDriver(model=model)
    if name == "claude+blyte":
        if model.startswith("gemini"):
            raise HarnessSpecError(
                f"claude+blyte needs a Claude model, got {model!r}; compare it in a separate run "
                "with --model claude-…, since harnesses in one run share a model"
            )
        from lab.engine.drivers.claude_cli import ClaudeCliDriver

        return ClaudeCliDriver(
            model=model,
            implementer_model=opts[0],
            report_dir=report_dir,
        )
    if name == "blyte+blyte":
        if not (model.startswith(("gemini", "vertex/gemini")) or "gemini" in model):
            raise HarnessSpecError(
                f"blyte+blyte needs a Gemini model, got {model!r}; compare it in a separate run "
                "with --model gemini-…, since harnesses in one run share a model"
            )
        from lab.engine.drivers.blyte_pair import BlytePairDriver

        return BlytePairDriver(
            model=model,
            implementer_model=opts[0],
            report_dir=report_dir,
        )
    if name in ("codex", "codex+blyte"):
        if model.startswith(("gemini", "claude", "sonnet", "opus", "haiku")):
            raise HarnessSpecError(
                f"{name} needs an OpenAI model, got {model!r}; compare it in a separate run "
                "with --model gpt-…, since harnesses in one run share a model"
            )
        from lab.engine.drivers.codex_cli import CodexCliDriver

        return CodexCliDriver(
            model=model,
            implementer_model=opts[0] if name == "codex+blyte" else None,
            report_dir=report_dir,
        )
    if name == "pi":
        from lab.engine.drivers.pi_cli import PiCliDriver

        return PiCliDriver(model=model)
    if name == "dsh":
        from lab.engine.drivers.dsh_cli import DshCliDriver

        return DshCliDriver(model=model)
    from lab.engine.drivers.blyte_native import BlyteNativeDriver

    return BlyteNativeDriver(
        model=model,
        context=next((o for o in opts if o in _BLYTE_CONTEXTS), "folded"),
        fold_budget=next(
            (int(m.group(1)) * 1000 for o in opts if (m := _FOLD_BUDGET_RE.fullmatch(o))), None
        ),
        report_dir=report_dir,
    )


def harness_of(run: RunTelemetry) -> str:
    return str((run.extra or {}).get("harness") or "unknown")


def by_harness(runs: List[RunTelemetry]) -> List[RunTelemetry]:
    """Copies of `runs` labelled by harness, so arm-keyed summaries group by harness."""
    return [replace(r, arm=harness_of(r)) for r in runs]


def compare_harnesses(runs: List[RunTelemetry], baseline: str) -> Dict[str, Dict[str, Any]]:
    """Pair every harness with `baseline`, task by task.

    Repeats count as a pass rate per task. Infra-skipped and void runs are excluded,
    consistent with `reporter.py`. A task the baseline did not run is excluded.
    """
    cells: Dict[str, Dict[str, List[RunTelemetry]]] = {}
    for r in runs:
        if is_infra_skip(r) or is_void_run(r):
            continue
        cells.setdefault(r.task_id, {}).setdefault(harness_of(r), []).append(r)

    out: Dict[str, Dict[str, Any]] = {}
    task_times: Dict[str, tuple[List[float], List[float]]] = {}
    for by_h in cells.values():
        base = by_h.get(baseline)
        if not base:
            continue
        b_rate = sum(x.passed for x in base) / len(base)
        b_cost = sum(x.cost_usd for x in base) / len(base)
        b_sec = sum(x.wall_clock_sec for x in base) / len(base)
        for h, h_runs in by_h.items():
            if h == baseline:
                continue
            h_rate = sum(x.passed for x in h_runs) / len(h_runs)
            h_sec = sum(x.wall_clock_sec for x in h_runs) / len(h_runs)
            e = out.setdefault(
                h,
                {
                    "tasks": 0,
                    "baseline_passes": 0.0,
                    "passes": 0.0,
                    "gained": 0,
                    "lost": 0,
                    "baseline_cost_usd": 0.0,
                    "cost_usd": 0.0,
                    "frontier_cost_usd": None,
                    "implementer_cost_usd": None,
                    "dispatches": None,
                    "baseline_seconds": 0.0,
                    "seconds": 0.0,
                    "baseline_median_seconds": 0.0,
                    "median_seconds": 0.0,
                },
            )
            e["tasks"] += 1
            e["baseline_passes"] += b_rate
            e["passes"] += h_rate
            e["gained"] += int(h_rate > b_rate)
            e["lost"] += int(h_rate < b_rate)
            e["baseline_cost_usd"] += b_cost
            e["cost_usd"] += sum(x.cost_usd for x in h_runs) / len(h_runs)
            for key in ("frontier_cost_usd", "implementer_cost_usd", "dispatches"):
                vals = [x.extra[key] for x in h_runs if x.extra is not None and key in x.extra]
                if vals:
                    mean_val = sum(vals) / len(vals)
                    e[key] = mean_val if e[key] is None else e[key] + mean_val
            e["baseline_seconds"] += b_sec
            e["seconds"] += h_sec
            b_list, h_list = task_times.setdefault(h, ([], []))
            b_list.append(b_sec)
            h_list.append(h_sec)

    for h, (b_list, h_list) in task_times.items():
        out[h]["baseline_median_seconds"] = round(statistics.median(b_list), 2) if b_list else 0.0
        out[h]["median_seconds"] = round(statistics.median(h_list), 2) if h_list else 0.0

    return out


def render_harness_comparison(runs: List[RunTelemetry], baseline: str) -> str:
    cmp = compare_harnesses(runs, baseline)
    if not cmp:
        return f"No paired results: no task was run by both `{baseline}` and another harness."
    lines = [
        f"## Harnesses against `{baseline}` (paired by task; same model, prompt and grader)",
        "",
        "| Harness | Paired tasks | Baseline passes | Passes | Gained | Lost | Baseline cost ($) | Cost ($) | Frontier cost ($) | Implementer cost ($) | Dispatches | Baseline time (s) | Time (s) | Baseline med (s) | Med time (s) |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for h in sorted(cmp):
        e = cmp[h]
        frontier = f"{e['frontier_cost_usd']:.2f}" if e["frontier_cost_usd"] is not None else ""
        implementer = (
            f"{e['implementer_cost_usd']:.2f}" if e["implementer_cost_usd"] is not None else ""
        )
        dispatches = f"{e['dispatches']:g}" if e["dispatches"] is not None else ""
        lines.append(
            f"| {h} | {e['tasks']} | {e['baseline_passes']:g} | {e['passes']:g} | "
            f"{e['gained']} | {e['lost']} | {e['baseline_cost_usd']:.2f} | {e['cost_usd']:.2f} | "
            f"{frontier} | {implementer} | {dispatches} | "
            f"{e['baseline_seconds']:.0f} | {e['seconds']:.0f} | "
            f"{e['baseline_median_seconds']:.0f} | {e['median_seconds']:.0f} |"
        )
    lines += [
        "",
        "Small n cannot support a claim: report the paired rows, not a headline rate.",
    ]
    return "\n".join(lines)
