"""Tests for modernized verifier hardening, runner controls, JSONL ledger, resume, smoke, and reporting."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.adapters.base import AgentDriver, DriverTelemetry, TurnBasedAdapter
from lab.engine.budget_policy import RunTelemetry
from lab.engine.extractor import extract_and_grade
from lab.engine.harnesses import compare_harnesses, render_harness_comparison
from lab.engine.reporter import (
    classify_failure_mode,
    generate_comparison_summary,
    render_failure_modes_table,
    render_markdown_report,
    render_summary_table,
)
from lab.engine.runner import AblationRunner
from lab.engine.verifier import VerifierOutcome
from lab.sandbox.docker_manager import ImageBuildError
from scripts.paired_run import (
    SMOKE_DEFAULT_BUDGET_SEC,
    SMOKE_DEFAULT_MAX_COST_USD,
    SMOKE_DEFAULT_REPEATS,
    _run,
    append_jsonl_record,
    build_parser,
    completed_resume_keys,
    load_existing_results,
    resolve_effective_args,
    select_smoke_tasks,
)


def _task(tmp_path: Path, name: str = "task-a", **kwargs: Any) -> TaskSpec:
    return TaskSpec(
        id=kwargs.pop("id", name),
        name=name,
        instruction="Do the thing.",
        docker_image=kwargs.pop("docker_image", "img:latest"),
        task_dir=kwargs.pop("task_dir", tmp_path),
        **kwargs,
    )


def _tel(
    task_id: str,
    *,
    arm: str = "bare",
    passed: bool = True,
    cost_usd: float = 0.1,
    wall_clock_sec: float = 10.0,
    failure_reason: str | None = None,
    extra: dict[str, Any] | None = None,
) -> RunTelemetry:
    return RunTelemetry(
        task_id=task_id,
        arm=arm,
        passed=passed,
        cost_usd=cost_usd,
        input_tokens=100,
        output_tokens=50,
        wall_clock_sec=wall_clock_sec,
        failure_reason=failure_reason,
        extra=extra or {},
    )


def test_extract_and_grade_propagates_verifier_network_mode(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    tests_dir = task_dir / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()

    task = _task(
        tmp_path,
        task_dir=task_dir,
        verifier_network_mode="bridge",
        timeout_sec=120.0,
    )
    fake_verifier = MagicMock()
    fake_verifier.run.return_value = VerifierOutcome(
        reward=1.0,
        exit_code=0,
        output="ok",
        reward_source="reward.json",
    )

    result = extract_and_grade(
        container=MagicMock(),
        task=task,
        arm="bare",
        logs_dir=logs,
        workspace_path=ws,
        verifier=fake_verifier,
    )

    assert result.passed is True
    assert fake_verifier.run.call_args.kwargs["network_mode"] == "bridge"
    assert fake_verifier.run.call_args.kwargs["task"] is task


def test_extract_and_grade_enforces_in_container_timeout(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    tests_dir = task_dir / "tests"
    tests_dir.mkdir(parents=True)
    ws = tmp_path / "ws"
    ws.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()

    task = _task(
        tmp_path,
        task_dir=task_dir,
        verification_cmd="sleep 30",
        timeout_sec=0.15,
    )

    class _SlowContainer:
        def __init__(self) -> None:
            self.killed = False

        def exec_run(self, *_args: Any, **_kwargs: Any) -> tuple[int, bytes]:
            time.sleep(2.0)
            return (0, b"")

        def kill(self) -> None:
            self.killed = True

    container = _SlowContainer()
    result = extract_and_grade(
        container=container,
        task=task,
        arm="bare",
        logs_dir=logs,
        workspace_path=ws,
    )

    assert result.passed is False
    assert container.killed is True
    assert "timed out" in str(result.failure_reason).lower()


def test_extract_and_grade_marks_verifier_crash_as_infra_skip(tmp_path: Path) -> None:
    task_dir = tmp_path / "task"
    tests_dir = task_dir / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "Dockerfile").write_text("FROM scratch\n", encoding="utf-8")
    ws = tmp_path / "ws"
    ws.mkdir()
    logs = tmp_path / "logs"
    logs.mkdir()

    task = _task(tmp_path, task_dir=task_dir)
    fake_verifier = MagicMock()
    fake_verifier.run.return_value = VerifierOutcome(
        reward=-1.0,
        exit_code=1,
        output="docker daemon error",
        reward_source="reward.json",
        crashed=True,
    )

    result = extract_and_grade(
        container=MagicMock(),
        task=task,
        arm="bare",
        logs_dir=logs,
        workspace_path=ws,
        verifier=fake_verifier,
    )

    assert result.passed is False
    assert result.infra_skip is True
    assert str(result.failure_reason).startswith("infrastructure:")


def test_runner_classifies_post_agent_image_build_error_as_infra_skip(tmp_path: Path) -> None:
    docker_mgr = MagicMock()
    docker_mgr.check_disk_space_or_prune.return_value = None
    runner = AblationRunner(workspace_root=tmp_path, docker_manager=docker_mgr)

    def _boom(_bp: Any) -> dict[str, Any]:
        raise ImageBuildError("verifier build crashed")

    tel = runner.run_task(
        task_id="t-img",
        arm="vanilla",
        image="img:latest",
        base_budget_sec=60.0,
        executor_fn=_boom,
    )

    assert tel.passed is False
    assert tel.extra.get("infra_skip") is True
    assert str(tel.failure_reason).startswith("infrastructure:")


def test_runner_periodic_disk_check_runs_even_with_active_workers(tmp_path: Path) -> None:
    docker_mgr = MagicMock()
    runner = AblationRunner(
        workspace_root=tmp_path,
        docker_manager=docker_mgr,
        disk_check_interval_sec=0.0,
    )
    runner._active_runs = 2
    runner._last_disk_check_monotonic = time.monotonic() - 10.0

    runner.run_task(
        task_id="t-disk",
        arm="vanilla",
        image="img:latest",
        base_budget_sec=60.0,
        executor_fn=lambda _bp: {"passed": True, "cost_usd": 0.01},
    )

    assert docker_mgr.check_disk_space_or_prune.call_count == 1


class _MultiTurnAdapter(TurnBasedAdapter):
    max_turns = 5

    @property
    def name(self) -> str:
        return "multi_turn_test"

    def prepare_workspace(self, workspace_path: Path) -> None:
        return None


def test_turn_based_adapter_enforces_turn_boundary_max_cost_and_monotonic_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "1.0")

    class _CostDriver(AgentDriver):
        def __init__(self) -> None:
            self.calls = 0

        def run(self, *_args: Any, **_kwargs: Any) -> DriverTelemetry:
            self.calls += 1
            return DriverTelemetry(
                success=True,
                raw_response="Should I proceed with the next step?",
                duration_seconds=1.0,
                cost_usd=0.60,
                input_tokens=100,
                output_tokens=50,
            )

    driver = _CostDriver()
    res = _MultiTurnAdapter().execute(
        tmp_path,
        _task(tmp_path),
        driver,
        timeout_sec=60.0,
    )

    assert driver.calls == 2
    assert res.provenance.get("cost_capped") is True
    assert "cost cap" in str(res.error_message).lower()

    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)

    class _SlowDriver(AgentDriver):
        def __init__(self) -> None:
            self.calls = 0

        def run(self, *_args: Any, **_kwargs: Any) -> DriverTelemetry:
            self.calls += 1
            time.sleep(0.15)
            return DriverTelemetry(
                success=True,
                raw_response="Should I proceed with the next step?",
                duration_seconds=0.15,
            )

    slow_driver = _SlowDriver()
    res_to = _MultiTurnAdapter().execute(
        tmp_path,
        _task(tmp_path),
        slow_driver,
        timeout_sec=0.1,
    )
    assert slow_driver.calls == 1
    assert "timed out" in str(res_to.error_message).lower()


def test_failure_modes_median_wall_time_and_compare_harnesses_exclusions() -> None:
    runs = [
        _tel("t1", passed=True, cost_usd=0.20, wall_clock_sec=10.0, extra={"harness": "agy"}),
        _tel(
            "t2",
            passed=False,
            cost_usd=0.30,
            wall_clock_sec=50.0,
            failure_reason="tests failed",
            extra={"harness": "agy"},
        ),
        _tel(
            "t3",
            passed=False,
            cost_usd=0.0,
            wall_clock_sec=5.0,
            failure_reason="infrastructure: docker crash",
            extra={"harness": "agy", "infra_skip": True},
        ),
        _tel(
            "t4",
            passed=False,
            cost_usd=0.0,
            wall_clock_sec=5.0,
            failure_reason="UNMEASURABLE: no sealed grader",
            extra={"harness": "agy"},
        ),
        _tel(
            "t1",
            passed=True,
            cost_usd=0.15,
            wall_clock_sec=20.0,
            extra={"harness": "blyte[folded]"},
        ),
        _tel(
            "t2",
            passed=True,
            cost_usd=0.25,
            wall_clock_sec=40.0,
            extra={"harness": "blyte[folded]"},
        ),
        _tel(
            "t3",
            passed=False,
            cost_usd=0.0,
            wall_clock_sec=5.0,
            failure_reason="infrastructure: verifier crashed",
            extra={"harness": "blyte[folded]", "infra_skip": True},
        ),
    ]

    assert classify_failure_mode(runs[0]) == "passed"
    assert classify_failure_mode(runs[1]) == "test_failed"
    assert classify_failure_mode(runs[2]) == "infra_skip"
    assert classify_failure_mode(runs[3]) == "void"
    assert (
        classify_failure_mode(
            _tel("x", passed=False, failure_reason="Task timed out", extra={"cost_capped": True})
        )
        == "cost_capped"
    )
    assert classify_failure_mode(_tel("x", passed=False, failure_reason="Timed out")) == "timeout"
    assert (
        classify_failure_mode(_tel("x", passed=False, failure_reason="Agent run failed: boom"))
        == "agent_error"
    )
    assert (
        classify_failure_mode(_tel("x", passed=False, failure_reason="git apply failed"))
        == "patch_error"
    )

    comp = compare_harnesses(runs, baseline="agy")
    assert comp["blyte[folded]"]["tasks"] == 2
    assert comp["blyte[folded]"]["baseline_passes"] == 1.0
    assert comp["blyte[folded]"]["passes"] == 2.0
    assert comp["blyte[folded]"]["baseline_median_seconds"] == 30.0
    assert comp["blyte[folded]"]["median_seconds"] == 30.0
    assert comp["blyte[folded]"]["gained"] == 1
    assert comp["blyte[folded]"]["lost"] == 0

    table = render_harness_comparison(runs, baseline="agy")
    assert "Med time (s)" in table

    summary = generate_comparison_summary(runs)
    assert "median_wall_clock_sec" in summary["bare"]
    assert "failure_modes" in summary["bare"]
    assert "Med Time" in render_summary_table(summary)
    assert "Failure Modes" in render_failure_modes_table(runs)
    md = render_markdown_report(runs, baseline="agy")
    assert "## Comparison Summary" in md
    assert "## Failure Modes" in md


def test_smoke_defaults_override_and_task_selection(tmp_path: Path) -> None:
    parser = build_parser()
    args = resolve_effective_args(parser.parse_args(["--smoke"]))
    assert args.repeats == SMOKE_DEFAULT_REPEATS
    assert args.budget_sec == SMOKE_DEFAULT_BUDGET_SEC
    assert args.max_cost == SMOKE_DEFAULT_MAX_COST_USD
    assert args.no_lease_extensions is True

    custom = resolve_effective_args(
        parser.parse_args(["--smoke", "--budget-sec", "900", "--max-cost", "2.5", "--repeats", "2"])
    )
    assert custom.budget_sec == 900.0
    assert custom.max_cost == 2.5
    assert custom.repeats == 2

    all_tasks = [
        _task(tmp_path, "other-1"),
        _task(tmp_path, "build-cython-ext"),
        _task(tmp_path, "scc-bounded-memory-spilling"),
        _task(tmp_path, "katex-multicolumn-array-spans"),
    ]
    picked = select_smoke_tasks(all_tasks)
    assert [t.name for t in picked] == ["build-cython-ext", "katex-multicolumn-array-spans"]

    fallback = select_smoke_tasks([_task(tmp_path, "a"), _task(tmp_path, "b"), _task(tmp_path, "c")])
    assert [t.name for t in fallback] == ["a", "b"]


def test_jsonl_ledger_resume_no_lease_extensions_max_total_cost_and_md_report(
    tmp_path: Path,
) -> None:
    out_jsonl = tmp_path / "sweep.jsonl"
    prior_done = _tel(
        "t1",
        arm="vanilla",
        passed=True,
        cost_usd=0.40,
        wall_clock_sec=12.0,
        extra={"repeat": 1},
    )
    prior_skip = _tel(
        "t2",
        arm="vanilla",
        passed=False,
        cost_usd=0.0,
        wall_clock_sec=1.0,
        failure_reason="infrastructure: docker glitch",
        extra={"repeat": 1, "infra_skip": True},
    )
    append_jsonl_record(out_jsonl, prior_done)
    append_jsonl_record(out_jsonl, prior_skip)

    loaded = load_existing_results(out_jsonl)
    assert len(loaded) == 2
    keys = completed_resume_keys(loaded, harness_mode=False)
    assert ("t1", "vanilla", 1) in keys
    assert ("t2", "vanilla", 1) not in keys

    tasks = [_task(tmp_path, "t1"), _task(tmp_path, "t2"), _task(tmp_path, "t3")]
    executed: list[tuple[str, float]] = []
    real_run_task_sig = inspect.signature(AblationRunner.run_task)

    def _fake_run_task(self: Any, **kwargs: Any) -> RunTelemetry:
        real_run_task_sig.bind(self, **kwargs)
        executed.append((kwargs["task_id"], kwargs["lease_extension_sec"]))
        return _tel(
            kwargs["task_id"],
            arm=kwargs["arm"],
            passed=True,
            cost_usd=0.70,
            wall_clock_sec=15.0,
        )

    mock_docker_client = MagicMock()
    mock_docker_client.images.list.return_value = []
    mock_docker_client.containers.list.return_value = []
    mock_driver = MagicMock()
    mock_driver.harness_name = "agy"

    parser = build_parser()
    args = parser.parse_args(
        [
            "--arms",
            "vanilla",
            "--concurrency",
            "1",
            "--no-lease-extensions",
            "--max-total-cost",
            "1.0",
            "--resume",
            "--out",
            str(out_jsonl),
            "--workspace-root",
            str(tmp_path / "ws_run"),
        ]
    )

    with (
        patch("lab.sandbox.docker_manager.docker.from_env", return_value=mock_docker_client),
        patch("scripts.paired_run.load_benchmark_tasks", return_value=tasks),
        patch("scripts.paired_run.AgyCliDriver", return_value=mock_driver),
        patch("lab.engine.runner.AblationRunner.run_task", new=_fake_run_task),
    ):
        rc = _run(args)

    assert rc == 0
    assert executed == [("t2", 0.0)]

    lines = [json.loads(line) for line in out_jsonl.read_text(encoding="utf-8").splitlines() if line]
    assert len(lines) == 3
    assert lines[-1]["task_id"] == "t2"

    md_path = out_jsonl.with_suffix(".md")
    assert md_path.is_file()
    md_text = md_path.read_text(encoding="utf-8")
    assert "Med Time" in md_text
    assert "## Failure Modes" in md_text
