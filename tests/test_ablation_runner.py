"""Tests for Ablation Runner and Reporter."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.budget_policy import RunTelemetry
from lab.engine.reporter import generate_comparison_summary


def test_generate_comparison_summary() -> None:
    telemetry_runs = [
        # Arm 1: Vanilla
        RunTelemetry(
            task_id="task-1",
            arm="vanilla",
            passed=False,
            wall_clock_sec=600.0,
            cost_usd=0.50,
            input_tokens=50000,
            output_tokens=2000,
            total_granted_budget_sec=900.0,
        ),
        RunTelemetry(
            task_id="task-2",
            arm="vanilla",
            passed=True,
            wall_clock_sec=400.0,
            cost_usd=0.35,
            input_tokens=40000,
            output_tokens=1500,
            total_granted_budget_sec=900.0,
        ),
        # Arm 2: Superpowers
        RunTelemetry(
            task_id="task-1",
            arm="superpowers",
            passed=True,
            wall_clock_sec=700.0,
            cost_usd=0.80,
            input_tokens=80000,
            output_tokens=3000,
            total_granted_budget_sec=900.0,
        ),
        RunTelemetry(
            task_id="task-2",
            arm="superpowers",
            passed=True,
            wall_clock_sec=500.0,
            cost_usd=0.60,
            input_tokens=60000,
            output_tokens=2500,
            total_granted_budget_sec=900.0,
        ),
        # Arm 3: Blyte (earned lease extension)
        RunTelemetry(
            task_id="task-1",
            arm="blyte",
            passed=True,
            wall_clock_sec=1400.0,
            cost_usd=1.10,
            input_tokens=110000,
            output_tokens=4000,
            milestones_completed=2,
            lease_extensions_earned_sec=1200.0,
            total_granted_budget_sec=2100.0,
        ),
        RunTelemetry(
            task_id="task-2",
            arm="blyte",
            passed=True,
            wall_clock_sec=650.0,
            cost_usd=0.70,
            input_tokens=70000,
            output_tokens=2800,
            milestones_completed=1,
            lease_extensions_earned_sec=1200.0,
            total_granted_budget_sec=2100.0,
        ),
    ]

    summary = generate_comparison_summary(telemetry_runs)
    assert len(summary) == 3

    # Check vanilla metrics
    vanilla = summary["vanilla"]
    assert vanilla["total_tasks"] == 2
    assert vanilla["passes"] == 1
    assert vanilla["pass_rate_pct"] == 50.0
    assert vanilla["total_cost_usd"] == 0.85

    # Check superpowers metrics
    sp = summary["superpowers"]
    assert sp["total_tasks"] == 2
    assert sp["passes"] == 2
    assert sp["pass_rate_pct"] == 100.0
    assert sp["total_cost_usd"] == 1.40

    # Check blyte metrics
    ss = summary["blyte"]
    assert ss["total_tasks"] == 2
    assert ss["passes"] == 2
    assert ss["pass_rate_pct"] == 100.0
    assert ss["total_cost_usd"] == 1.80
    assert ss["total_lease_extensions_sec"] == 2400.0


def test_ablation_runner_execution_and_cleanup() -> None:
    from lab.engine.runner import AblationRunner

    mock_docker_mgr = MagicMock()
    runner = AblationRunner(docker_manager=mock_docker_mgr)

    def mock_executor(policy):
        policy.record_milestone_progress("M1")
        return {"passed": True, "cost_usd": 0.45, "input_tokens": 12000, "output_tokens": 500}

    telemetry = runner.run_task(
        task_id="mock-task-1",
        arm="blyte",
        image="mock:latest",
        base_budget_sec=900.0,
        lease_extension_sec=1200.0,
        executor_fn=mock_executor,
    )

    assert telemetry.passed is True
    assert telemetry.milestones_completed == 1
    assert telemetry.lease_extensions_earned_sec == 1200.0
    assert telemetry.total_granted_budget_sec == 2100.0
    assert telemetry.cost_usd == 0.45

    # Check that disk check and cleanup were called
    mock_docker_mgr.check_disk_space_or_prune.assert_called_once()
    mock_docker_mgr.prune_ephemeral_resources.assert_called_once()


def _fake_sandbox_factory(mock_container):
    """Build a run_sandbox stand-in that writes a passing verifier artifact."""
    from contextlib import contextmanager

    @contextmanager
    def fake_run_sandbox(image, logs_dir, container_name, **kwargs):
        vdir = logs_dir / "verifier"
        vdir.mkdir(parents=True, exist_ok=True)
        (vdir / "reward.json").write_text('{"reward": 1.0, "exit_code": 0}')
        adir = logs_dir / "artifacts"
        adir.mkdir(parents=True, exist_ok=True)
        (adir / "model.patch").write_text("diff --git a/x b/x")
        mock_container.exec_run.return_value = (0, b"All tests passed")
        fake_run_sandbox.kwargs = kwargs
        yield mock_container

    return fake_run_sandbox


def test_ablation_runner_live_path_requires_explicit_driver(tmp_path) -> None:
    # The live path must never silently substitute a mock agent.
    from lab.engine.runner import AblationRunner

    mock_docker_mgr = MagicMock()
    runner = AblationRunner(docker_manager=mock_docker_mgr, workspace_root=tmp_path / "workspaces")

    telemetry = runner.run_task(
        task_id="test/sample-task",
        arm="vanilla",
        image="test:latest",
        base_budget_sec=600.0,
    )

    assert telemetry.passed is False
    assert "No agent driver configured" in str(telemetry.failure_reason)
    mock_docker_mgr.run_sandbox.assert_not_called()


def test_ablation_runner_default_execution_mounts_workspace_into_container(tmp_path) -> None:
    from lab.engine.adapters.base import AgentDriver, DriverTelemetry
    from lab.engine.runner import CONTAINER_MOUNT_ROOT, AblationRunner

    class StubDriver(AgentDriver):
        def run(
            self,
            task,
            workspace_path,
            prompt_override=None,
            conversation_id=None,
            timeout_sec=3600.0,
            container=None,
        ) -> DriverTelemetry:
            (workspace_path / "solution.py").write_text("# solved\n")
            return DriverTelemetry(
                success=True,
                raw_response="Done.",
                duration_seconds=1.0,
                input_tokens=10,
                output_tokens=5,
                cost_usd=0.01,
            )

    mock_docker_mgr = MagicMock()
    mock_container = MagicMock()
    fake_sandbox = _fake_sandbox_factory(mock_container)
    mock_docker_mgr.run_sandbox.side_effect = fake_sandbox

    runner = AblationRunner(
        docker_manager=mock_docker_mgr,
        workspace_root=tmp_path / "workspaces",
        default_driver=StubDriver(),
        keep_workspaces=True,
    )

    # A sealed grader is required for a run to be gradeable at all: without tests_dir the
    # harness now records the task unmeasurable rather than running the agent's own tests.
    task_dir = tmp_path / "sample-task"
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "tests" / "test_held_out.py").write_text("def test_x():\n    assert True\n")

    telemetry = runner.run_task(
        task_id="test/sample-task",
        arm="vanilla",
        image="test:latest",
        base_budget_sec=600.0,
        task_spec=TaskSpec(
            id="test/sample-task",
            name="sample-task",
            instruction="Solve it",
            docker_image="test:latest",
            verification_cmd="pytest tests/",
            task_dir=task_dir,
        ),
    )

    assert telemetry.passed is True
    assert telemetry.arm == "vanilla"
    assert telemetry.task_id == "test/sample-task"
    mock_docker_mgr.run_sandbox.assert_called_once()
    mock_docker_mgr.prune_ephemeral_resources.assert_called_once()

    # The agent's workspace and the grader's /app must be the same filesystem.
    kwargs = fake_sandbox.kwargs
    volumes = kwargs["volumes"]
    assert len(volumes) == 1
    host_path, bind_spec = next(iter(volumes.items()))
    assert bind_spec == {"bind": CONTAINER_MOUNT_ROOT, "mode": "rw"}
    assert (Path(host_path) / "solution.py").is_file(), (
        "The mounted host directory must contain the agent's work"
    )
    # Spec-mandated container quotas.
    assert kwargs["nano_cpus"] == int(2.5 * 1e9)
    assert kwargs["mem_limit"] == "4g"


def test_run_cohort_refuses_to_dispatch_when_host_is_exhausted() -> None:
    from lab.engine.runner import AblationRunner, InsufficientResourcesError

    governor = MagicMock()
    governor.calculate_max_concurrency.return_value = 0
    runner = AblationRunner(docker_manager=MagicMock(), governor=governor)

    with pytest.raises(InsufficientResourcesError):
        runner.run_cohort(
            tasks=[{"task_id": "t1"}],
            arms=["vanilla"],
            executor_fn=lambda policy: {"passed": True},
        )


def test_run_cohort_forwards_task_specs_and_driver() -> None:
    from lab.benchmarks.task_loader import TaskSpec
    from lab.engine.runner import AblationRunner

    governor = MagicMock()
    governor.calculate_max_concurrency.return_value = 2
    runner = AblationRunner(docker_manager=MagicMock(), governor=governor)

    spec = TaskSpec(
        id="org/task-1",
        name="task-1",
        instruction="Fix it.",
        docker_image="img:latest",
        agent_timeout_sec=1234.0,
    )
    driver = MagicMock()

    with patch.object(runner, "run_task") as mock_run_task:
        mock_run_task.return_value = MagicMock(passed=True)
        runner.run_cohort(tasks=[spec], arms=["vanilla"], driver=driver)

    kwargs = mock_run_task.call_args.kwargs
    assert kwargs["task_spec"] is spec
    assert kwargs["driver"] is driver
    assert kwargs["task_id"] == "org/task-1"
    assert kwargs["image"] == "img:latest"
    assert kwargs["base_budget_sec"] == 1234.0


def _failed(arm: str, reason: str) -> RunTelemetry:
    return RunTelemetry(
        task_id="t",
        arm=arm,
        passed=False,
        wall_clock_sec=1.0,
        cost_usd=0.1,
        input_tokens=1,
        output_tokens=1,
        failure_reason=reason,
    )


def test_summarize_failures_clusters_like_failures() -> None:
    from lab.engine.reporter import summarize_failures

    runs = [
        _failed("blyte", "Verification gate failed for milestone 'Task 2: Wire adapter'"),
        _failed("blyte", "Verification gate failed for milestone 'Task 9: Add CLI'"),
        _failed("vanilla", "Exhausted maximum turns (50) without completion"),
        RunTelemetry(
            task_id="t",
            arm="vanilla",
            passed=True,
            wall_clock_sec=1.0,
            cost_usd=0.1,
            input_tokens=1,
            output_tokens=1,
        ),
    ]
    clusters = summarize_failures(runs)

    # Two gate failures differing only by milestone name must collapse to one cluster.
    assert clusters["blyte"] == [
        {"signature": "Verification gate failed for milestone '...'", "count": 2}
    ]
    assert clusters["vanilla"][0]["count"] == 1
    # Passing runs contribute nothing.
    assert sum(e["count"] for e in clusters["vanilla"]) == 1


def test_run_cohort_sizes_concurrency_on_declared_task_memory() -> None:
    """A cohort of 8 GB tasks must not be dispatched at the 4 GB default width."""
    from lab.benchmarks.task_loader import TaskSpec
    from lab.engine.runner import AblationRunner

    governor = MagicMock()
    governor.calculate_max_concurrency.return_value = 2
    runner = AblationRunner(docker_manager=MagicMock(), governor=governor)

    specs = [
        TaskSpec(
            id=f"org/t{i}",
            name=f"t{i}",
            instruction="go",
            docker_image="img",
            memory_mb=8192,
        )
        for i in range(3)
    ]

    with patch.object(runner, "run_task") as mock_run_task:
        mock_run_task.return_value = MagicMock(passed=True)
        runner.run_cohort(tasks=specs, arms=["vanilla"], driver=MagicMock())

    kwargs = governor.calculate_max_concurrency.call_args.kwargs
    assert kwargs["ram_gb_per_worker"] == 8.0


def _paired(task: str, arm: str, passed: bool, cost: float, harness: str = "agy") -> RunTelemetry:
    return RunTelemetry(
        task_id=task, arm=arm, passed=passed, wall_clock_sec=1.0, cost_usd=cost,
        input_tokens=0, output_tokens=0, extra={"harness": harness},
    )


def test_lift_is_measured_per_harness_and_task_pair() -> None:
    from lab.engine.reporter import compute_control_plane_lift

    runs = [
        _paired("t1", "vanilla", False, 0.1), _paired("t1", "blyte", True, 0.2),
        _paired("t2", "vanilla", True, 0.1), _paired("t2", "blyte", True, 0.2),
        _paired("t3", "vanilla", True, 0.1), _paired("t3", "blyte", False, 0.2),
    ]
    lift = compute_control_plane_lift(runs)["agy+blyte"]

    assert lift["paired_tasks"] == 3
    assert lift["gained"] == ["t1"]
    assert lift["lost"] == ["t3"]
    assert lift["lift_pct_points"] == 0.0  # 2/3 both ways: no net lift
    assert lift["cost_ratio"] == 2.0


def test_lift_never_compares_across_different_harnesses() -> None:
    # A claude baseline must not be used as the baseline for an agy arm.
    from lab.engine.reporter import compute_control_plane_lift

    runs = [
        _paired("t1", "vanilla", False, 0.1, harness="claude-code"),
        _paired("t1", "blyte", True, 0.2, harness="agy"),
    ]
    assert compute_control_plane_lift(runs) == {}


def test_runs_without_a_baseline_partner_are_excluded() -> None:
    from lab.engine.reporter import compute_control_plane_lift

    runs = [_paired("t1", "blyte", True, 0.2)]  # no vanilla partner
    assert compute_control_plane_lift(runs) == {}


def test_small_sample_warning_is_shown() -> None:
    from lab.engine.reporter import render_lift_report

    runs = [_paired("t1", "vanilla", False, 0.1), _paired("t1", "blyte", True, 0.2)]
    report = render_lift_report(runs)
    assert "one task is worth 100.0pp" in report


def test_workspace_deleted_by_default_and_guard_activity_archived(tmp_path: Path) -> None:
    from lab.engine.adapters.base import AgentDriver, DriverTelemetry
    from lab.engine.runner import AblationRunner

    class StubDriver(AgentDriver):
        def run(
            self,
            task,
            workspace_path,
            prompt_override=None,
            conversation_id=None,
            timeout_sec=3600.0,
            container=None,
        ) -> DriverTelemetry:
            (workspace_path / "solution.py").write_text("# solved\n")
            state_dir = workspace_path / ".agent-state"
            state_dir.mkdir(parents=True, exist_ok=True)
            (state_dir / "guard-activity.jsonl").write_text(
                '{"kind": "read_whole", "decision": "allow", "target": "solution.py", "lines": 10}\n',
                encoding="utf-8",
            )
            # Sibling directory under run_dir (e.g. mcp/) must not be deleted.
            (workspace_path.parent / "mcp").mkdir(exist_ok=True)
            return DriverTelemetry(
                success=True,
                raw_response="Done.",
                duration_seconds=1.0,
                input_tokens=10,
                output_tokens=5,
                cost_usd=0.01,
            )

    mock_docker_mgr = MagicMock()
    mock_container = MagicMock()
    mock_docker_mgr.run_sandbox.side_effect = _fake_sandbox_factory(mock_container)

    task_dir = tmp_path / "sample-task"
    (task_dir / "tests").mkdir(parents=True)
    (task_dir / "tests" / "test_held_out.py").write_text("def test_x():\n    assert True\n")

    runner = AblationRunner(
        docker_manager=mock_docker_mgr,
        workspace_root=tmp_path / "workspaces",
        default_driver=StubDriver(),
    )
    telemetry = runner.run_task(
        task_id="test/sample-task",
        arm="vanilla",
        image="test:latest",
        base_budget_sec=600.0,
        task_spec=TaskSpec(
            id="test/sample-task",
            name="sample-task",
            instruction="Solve it",
            docker_image="test:latest",
            verification_cmd="pytest tests/",
            task_dir=task_dir,
        ),
    )

    assert telemetry.passed is True
    logs_dir = Path(telemetry.extra["logs_dir"])
    run_dir = logs_dir.parent
    assert not (run_dir / "workspace").exists()
    assert (logs_dir / "run.json").is_file()
    archived = logs_dir / "artifacts" / "guard-activity.jsonl"
    assert archived.is_file()
    assert "solution.py" in archived.read_text(encoding="utf-8")
    assert (run_dir / "mcp").is_dir()


def test_workspace_deleted_when_driver_raises_and_telemetry_unchanged(tmp_path: Path) -> None:
    from lab.engine.adapters.base import AgentDriver, DriverTelemetry
    from lab.engine.runner import AblationRunner

    captured_ws: list[Path] = []

    class RaisingDriver(AgentDriver):
        def run(
            self,
            task,
            workspace_path,
            prompt_override=None,
            conversation_id=None,
            timeout_sec=3600.0,
            container=None,
        ) -> DriverTelemetry:
            captured_ws.append(workspace_path)
            (workspace_path / "partial.py").write_text("# crash\n")
            raise RuntimeError("driver exploded")

    mock_docker_mgr = MagicMock()
    mock_container = MagicMock()
    mock_docker_mgr.run_sandbox.side_effect = _fake_sandbox_factory(mock_container)

    runner = AblationRunner(
        docker_manager=mock_docker_mgr,
        workspace_root=tmp_path / "workspaces",
        default_driver=RaisingDriver(),
    )
    telemetry = runner.run_task(
        task_id="test/crash-task",
        arm="vanilla",
        image="test:latest",
        base_budget_sec=600.0,
    )

    assert telemetry.passed is False
    assert telemetry.failure_reason == "driver exploded"
    assert len(captured_ws) == 1
    ws_path = captured_ws[0]
    assert not ws_path.exists()
    assert (ws_path.parent / "logs" / "run.json").is_file()


def test_paired_run_keep_workspaces_flag(tmp_path: Path) -> None:
    from scripts.paired_run import _run, build_parser

    parser = build_parser()
    default_args = parser.parse_args([])
    assert default_args.keep_workspaces is False

    keep_args = parser.parse_args(["--keep-workspaces"])
    assert keep_args.keep_workspaces is True

    args = parser.parse_args(
        [
            "--task",
            str(tmp_path / "task"),
            "--arms",
            "vanilla",
            "--concurrency",
            "1",
            "--workspace-root",
            str(tmp_path / "runs"),
            "--keep-workspaces",
        ]
    )
    mock_task = TaskSpec(
        id="t1",
        name="t1",
        instruction="solve",
        docker_image="img:1",
        task_dir=tmp_path / "task",
    )
    mock_tel = RunTelemetry(
        task_id="t1",
        arm="vanilla",
        passed=True,
        wall_clock_sec=1.0,
        cost_usd=0.01,
        input_tokens=1,
        output_tokens=1,
    )
    with patch("scripts.paired_run.load_task_from_dir", return_value=mock_task), \
         patch("scripts.paired_run.AgyCliDriver", return_value=MagicMock(harness_name="agy")), \
         patch("scripts.paired_run.ImageTracker"), \
         patch("scripts.paired_run.AblationRunner") as mock_runner_cls:
        mock_runner_cls.return_value.run_task.return_value = mock_tel
        rc = _run(args)

    assert rc == 0
    assert mock_runner_cls.call_args.kwargs["keep_workspaces"] is True


def test_guard_activity_and_read_budget_find_archived_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import sys

    from scripts.archive import guard_activity, read_budget

    logs_dir = tmp_path / "logs"
    artifacts_dir = logs_dir / "artifacts"
    artifacts_dir.mkdir(parents=True)
    trace_line = (
        '{"kind": "read_window", "decision": "allow", "target": "src/main.py", '
        '"lines": 500, "start": 1, "end": 200}\n'
    )
    (artifacts_dir / "guard-activity.jsonl").write_text(trace_line, encoding="utf-8")

    monkeypatch.setattr(sys, "argv", ["guard_activity.py", str(logs_dir)])
    assert guard_activity.main() == 0
    out = capsys.readouterr().out
    assert "1 guard evaluations" in out

    monkeypatch.setattr(sys, "argv", ["read_budget.py", str(logs_dir)])
    assert read_budget.main() == 0
    out = capsys.readouterr().out
    assert "1 file(s) read with windows" in out

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    monkeypatch.setattr(sys, "argv", ["guard_activity.py", str(empty_dir)])
    assert guard_activity.main() == 1
    err = capsys.readouterr().err
    assert ".agent-state/guard-activity.jsonl" in err
    assert "artifacts/guard-activity.jsonl" in err

    monkeypatch.setattr(sys, "argv", ["read_budget.py", str(empty_dir)])
    assert read_budget.main() == 1
    err = capsys.readouterr().err
    assert ".agent-state/guard-activity.jsonl" in err
    assert "artifacts/guard-activity.jsonl" in err

