"""Blind patch extraction and held-out verifier scoring.

Executes uniformly across all harnesses and arms.
Extracts git diff patches against the task base commit and grades
using the held-out verification command and verifier/reward.json.
"""

from __future__ import annotations

import concurrent.futures
from dataclasses import dataclass
import io
import json
import logging
from pathlib import Path
import shutil
import tarfile
from typing import Any, Callable

from lab.engine.void import UNMEASURABLE_PREFIX
from lab.sandbox.docker_manager import ImageBuildError

logger = logging.getLogger("blyte_eval.extractor")

HARNESS_ARTIFACTS = (
    "AGENTS.md",
    "GEMINI.md",
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    ".agents/",
    "plan.md",
    ".agent-state/",
    "run-in-container",
    ".pi/",
    ".opencode/",
    "opencode.json",
)


@dataclass
class EvaluationResult:
    """Outcome of blind verification and patch extraction."""

    task_id: str
    arm: str
    passed: bool
    reward: float | None
    exit_code: int
    patch_path: Path | None
    state_json_path: Path | None
    failure_reason: str | None = None
    stats: dict[str, Any] | None = None
    infra_skip: bool = False
    apply_failed: bool = False


def compute_test_metrics(stats: dict[str, Any] | None, passed: bool) -> dict[str, Any]:
    """Compute normalized test pass fractions and counts from verifier statistics.

    Extracts granular Fail-to-Pass (F2P) and Pass-to-Pass (P2P) statistics when
    available, falling back to top-level pass/fail status when test telemetry is absent.

    Parameters:
        stats: Raw dictionary of verifier output metrics (e.g. from reward.json), or None.
        passed: Boolean indicating whether evaluation strictly passed.

    Returns:
        Dictionary containing:
            - test_pass_fraction: Float in [0.0, 1.0] representing overall test passing fraction.
            - f2p_fraction: Float in [0.0, 1.0] or None if F2P tests are absent.
            - p2p_fraction: Float in [0.0, 1.0] or None if P2P tests are absent.
            - tests_passed: Total integer count of passed tests or None if absent.
            - tests_total: Total integer count of executed tests or None if absent.
    """
    if stats is None:
        # Fallback when no granular test statistics exist in reward.json.
        return {
            "test_pass_fraction": 1.0 if passed else 0.0,
            "f2p_fraction": None,
            "p2p_fraction": None,
            "tests_passed": None,
            "tests_total": None,
        }

    # Check for CTRF / SWE-bench f2p and p2p metrics in the statistics dictionary.
    has_f2p = stats.get("f2p_total") is not None
    has_p2p = stats.get("p2p_total") is not None

    if has_f2p or has_p2p:
        f2p_total = int(stats.get("f2p_total") or 0)
        f2p_passed = int(stats.get("f2p_passed") or 0)
        p2p_total = int(stats.get("p2p_total") or 0)
        p2p_passed = int(stats.get("p2p_passed") or 0)

        # Calculate suite fractions, returning None when no tests were present in that suite.
        f2p_fraction = (f2p_passed / f2p_total) if f2p_total > 0 else None
        p2p_fraction = (p2p_passed / p2p_total) if p2p_total > 0 else None

        # Aggregate total test counts across fail-to-pass and pass-to-pass suites.
        tests_passed = f2p_passed + p2p_passed
        tests_total = f2p_total + p2p_total

        # Guard against division by zero when both suites are empty.
        if tests_total > 0:
            test_pass_fraction = tests_passed / tests_total
        else:
            test_pass_fraction = 1.0 if passed else 0.0

        return {
            "test_pass_fraction": test_pass_fraction,
            "f2p_fraction": f2p_fraction,
            "p2p_fraction": p2p_fraction,
            "tests_passed": tests_passed,
            "tests_total": tests_total,
        }

    # Check for generic test counters if f2p/p2p are not provided.
    if stats.get("tests_total") is not None:
        tests_total = int(stats.get("tests_total") or 0)
        tests_passed = int(stats.get("tests_passed") or 0)
        test_pass_fraction = (tests_passed / tests_total) if tests_total > 0 else (1.0 if passed else 0.0)
        return {
            "test_pass_fraction": test_pass_fraction,
            "f2p_fraction": None,
            "p2p_fraction": None,
            "tests_passed": tests_passed,
            "tests_total": tests_total,
        }

    # Fallback when stats dictionary contains neither f2p/p2p nor tests_total counters.
    return {
        "test_pass_fraction": 1.0 if passed else 0.0,
        "f2p_fraction": None,
        "p2p_fraction": None,
        "tests_passed": None,
        "tests_total": None,
    }


def _extract_blind_patch(
    container: Any,
    task: Any,
    logs_dir: Path,
    workspace_path: Path | None = None,
) -> Path | None:
    """Extract patch by committing workspace changes and running task collection commands."""
    artifacts_dir = logs_dir / "artifacts"
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    patch_file = artifacts_dir / "model.patch"

    # 1. Keep harness scaffolding out of the graded artifact, then commit the
    #    agent's work in /app and extract the diff against the task base commit.
    exclusions = " ".join(HARNESS_ARTIFACTS)
    container.exec_run(
        'bash -c "'
        "mkdir -p /app/.git/info && "
        f"printf '%s\n' {exclusions} >> /app/.git/info/exclude"
        '"'
    )
    base_commit = getattr(task, "base_commit", None)
    container.exec_run(
        'bash -c "'
        "git config --global --add safe.directory /app && "
        "git -C /app add -A && "
        "git -C /app -c user.name='Eval' -c user.email='eval@local' commit -m 'Auto-commit agent solution' || true"
        '"'
    )

    # Prefer the task's own collect command: it is the benchmark's definition of
    # how a patch is produced, and diverging from it makes our artifact non-comparable.
    collect_commands = list(getattr(task, "collect_commands", None) or [])
    if collect_commands:
        for collect_cmd in collect_commands:
            container.exec_run(f'bash -c "{collect_cmd}"')
    elif base_commit:
        diff_cmd = f"git -C /app diff --binary {base_commit} HEAD > /logs/artifacts/model.patch || true"
        container.exec_run(f'bash -c "mkdir -p /logs/artifacts && {diff_cmd}"')

    return patch_file if patch_file.is_file() else None


def _inject_tests_to_container(container: Any, tests_dir: Path) -> None:
    """Inject tests directory into container at /tests using AnswerKeyGuard."""
    from lab.sandbox.answer_key import AnswerKeyGuard

    guard = AnswerKeyGuard()
    with guard.temporarily_readable(tests_dir) as readable_tests:
        bio = io.BytesIO()
        with tarfile.open(fileobj=bio, mode="w") as tar:
            tar.add(str(readable_tests), arcname="tests")
        bio.seek(0)
        container.put_archive("/", bio.read())


def _unmeasurable_result(
    task_id: str,
    arm: str,
    reason: str,
    patch_path: Path | None,
    logs_dir: Path,
    recorder: Any | None,
) -> EvaluationResult:
    """Record a task that cannot be graded, rather than scoring it.

    A task with no sealed grader is not a task the agent failed -- it is a task nobody can
    mark. Scoring it as a failure understates every arm; scoring the agent's own tests as a
    pass overstates whichever arm happens to write tests. Both have happened here.
    """
    if recorder is not None:
        try:
            recorder.record_verifier_output(f"{UNMEASURABLE_PREFIX} {reason}")
        except Exception:
            pass
    return EvaluationResult(
        task_id=task_id,
        arm=arm,
        passed=False,
        reward=None,
        exit_code=-1,
        patch_path=patch_path,
        state_json_path=None,
        failure_reason=f"{UNMEASURABLE_PREFIX} {reason}",
        stats={"unmeasurable": True},
    )


def extract_and_grade(
    container: Any,
    task: Any,
    arm: str,
    logs_dir: Path,
    workspace_path: Path | None = None,
    recorder: Any | None = None,
    verifier: Any | None = None,
    enable_network: Callable[[], None] | None = None,
) -> EvaluationResult:
    """Extract patch, run verification, and record structured evaluation artifacts."""
    task_id = getattr(task, "id", None) or getattr(task, "task_id", "unknown_task")

    # 1. Blind patch extraction: identical mechanics across all arms.
    patch_path: Path | None = None
    base_commit = getattr(task, "base_commit", None)
    if base_commit:
        patch_path = _extract_blind_patch(
            container=container,
            task=task,
            logs_dir=logs_dir,
            workspace_path=workspace_path,
        )
    else:
        logger.warning(
            "Task %s has no base_commit; skipping patch extraction for arm %s "
            "(set metadata.base_commit_hash in task.toml to capture patches).",
            task_id,
            arm,
        )

    verifier_reward: float | None = None
    verifier_stats: dict[str, Any] | None = None
    verifier_ran_held_out = False
    verifier_infra_reason: str | None = None
    apply_failed = False

    tests_dir = getattr(task, "tests_dir", None)
    is_in_container = getattr(task, "has_verifier_dockerfile", None) is False

    if verifier is not None and tests_dir is not None and not is_in_container:
        declared_net = getattr(task, "verifier_network_mode", None)
        if declared_net is not None:
            from lab.engine.runner import resolve_network_mode

            verifier_network_mode = resolve_network_mode(declared_net)
        else:
            verifier_network_mode = "none"

        try:
            outcome = verifier.run(
                task=task,
                logs_dir=logs_dir,
                network_mode=verifier_network_mode,
            )
            exit_code = outcome.exit_code
            output_str = outcome.output
            verifier_reward = outcome.reward
            verifier_stats = outcome.stats
            verifier_ran_held_out = True
            apply_failed = bool(getattr(outcome, "apply_failed", False))
            if getattr(outcome, "crashed", False) or verifier_reward == -1.0:
                logger.error(
                    "Held-out verifier crashed for %s; recording as infrastructure skip",
                    task_id,
                )
                verifier_infra_reason = (
                    f"infrastructure: held-out verifier crashed for {task_id} "
                    f"(exit_code={exit_code}, reward={verifier_reward})"
                )
        except ImageBuildError as err:
            logger.error("Held-out verifier image build failed for %s: %s", task_id, err)
            exit_code = 1
            output_str = f"Held-out verifier image build failed: {err}"
            verifier_infra_reason = f"infrastructure: verifier image build failed: {err}"
        except Exception as err:
            logger.error("Held-out verifier failed for %s: %s", task_id, err)
            exit_code = 1
            output_str = f"Held-out verifier could not run: {err}"
    else:
        if enable_network is not None:
            try:
                enable_network()
            except Exception as err:
                logger.error("Failed to enable network for grading %s: %s", task_id, err)

        if tests_dir is not None and getattr(tests_dir, "is_dir", lambda: False)() and hasattr(container, "put_archive"):
            try:
                _inject_tests_to_container(container, tests_dir)
            except Exception as err:
                logger.warning("Failed to inject tests into container for %s: %s", task_id, err)
        elif tests_dir is None:
            logger.error(
                "Task %s ships no held-out tests; refusing to grade it against the agent's "
                "own tests/ directory. Recorded as unmeasurable.",
                task_id,
            )
            return _unmeasurable_result(
                task_id=task_id,
                arm=arm,
                reason=(
                    "No held-out verifier: task ships no tests/ directory, and grading "
                    "against the agent's own tests would be self-grading"
                ),
                patch_path=patch_path,
                logs_dir=logs_dir,
                recorder=recorder,
            )

        verification_cmd = getattr(task, "verification_cmd", None) or "pytest"
        env_env = getattr(task, "env", None) or {}
        verifier_env = getattr(task, "verifier_env", None) or {}
        combined_env = {**env_env, **verifier_env}
        exec_kwargs: dict[str, Any] = {}
        if combined_env:
            exec_kwargs["environment"] = combined_env

        verifier_timeout_sec = (
            getattr(task, "verifier_timeout_sec", None)
            or getattr(task, "timeout_sec", None)
            or 1800.0
        )

        def _exec_in_container() -> Any:
            try:
                return container.exec_run(verification_cmd, workdir="/app", **exec_kwargs)
            except TypeError:
                return container.exec_run(verification_cmd, **exec_kwargs)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_exec_in_container)
            try:
                exec_res = future.result(timeout=verifier_timeout_sec)
            except (TimeoutError, concurrent.futures.TimeoutError):
                logger.error(
                    "In-container verifier timed out after %ss for task=%s; killing container",
                    verifier_timeout_sec,
                    task_id,
                )
                try:
                    container.kill()
                except Exception:
                    pass
                exec_res = (
                    124,
                    f"Verifier timed out after {verifier_timeout_sec}s".encode("utf-8"),
                )

        if isinstance(exec_res, tuple):
            exit_code, output = exec_res
        else:
            exit_code = getattr(exec_res, "exit_code", 1)
            output = getattr(exec_res, "output", b"")
        output_str = (
            output.decode("utf-8", errors="replace") if isinstance(output, bytes) else str(output)
        )

    if recorder is not None:
        recorder.record_verifier_output(output_str)

    reward: float | None = verifier_reward
    stats: dict[str, Any] | None = verifier_stats
    if not verifier_ran_held_out and verifier_infra_reason is None:
        verifier_dir = logs_dir / "verifier"
        reward_json_path = verifier_dir / "reward.json"
        reward_txt_path = verifier_dir / "reward.txt"
        ctrf_json_path = verifier_dir / "ctrf.json"

        if reward_json_path.is_file():
            try:
                data = json.loads(reward_json_path.read_text(encoding="utf-8"))
                stats = data
                apply_failed = bool(data.get("apply_failed", False))
                if "reward" in data and data["reward"] is not None:
                    reward = float(data["reward"])
                    if reward == -1.0:
                        verifier_infra_reason = (
                            f"infrastructure: in-container verifier crashed for {task_id} (reward=-1.0)"
                        )
                        reward = None
            except Exception as err:
                logger.warning("Failed to parse %s: %s", reward_json_path, err)
        elif reward_txt_path.is_file():
            try:
                val = float(reward_txt_path.read_text(encoding="utf-8").strip())
                if val == -1.0:
                    verifier_infra_reason = (
                        f"infrastructure: in-container verifier crashed for {task_id} (reward.txt=-1.0)"
                    )
                    reward = None
                else:
                    reward = None if val < 0 else val
            except Exception as err:
                logger.warning("Failed to parse %s: %s", reward_txt_path, err)

        if ctrf_json_path.is_file() and (stats is None or "tests_total" not in stats):
            try:
                ctrf_data = json.loads(ctrf_json_path.read_text(encoding="utf-8"))
                summary = ctrf_data.get("results", {}).get("summary", {})
                t_total = summary.get("tests")
                t_passed = summary.get("passed")
                if t_total is not None and isinstance(t_total, int):
                    stats = {
                        **(stats or {}),
                        "tests_total": t_total,
                        "tests_passed": int(t_passed or 0),
                    }
            except Exception as err:
                logger.warning("Failed to parse %s: %s", ctrf_json_path, err)

        if reward is None and tests_dir is None:
            reward = 1.0 if exit_code == 0 else 0.0

    infra_skip = verifier_infra_reason is not None
    if infra_skip:
        passed = False
        failure_reason = verifier_infra_reason
    elif exit_code == 0 and reward is not None and reward >= 1.0:
        passed = True
        failure_reason = None
    else:
        passed = False
        reasons: list[str] = []
        if exit_code != 0:
            reasons.append(f"Verification exit code {exit_code}")
        if reward is None:
            reasons.append("Missing or invalid verifier/reward.json or reward.txt")
        elif reward < 1.0:
            reasons.append(f"Reward was {reward} < 1.0")
        failure_reason = f"Verification failed: {', '.join(reasons)}\nOutput: {output_str[-500:]}"

    state_json_path: Path | None = None
    if workspace_path is not None:
        source_state = workspace_path / ".agent-state" / "state.json"
        if source_state.is_file():
            state_json_path = logs_dir / "state.json"
            shutil.copy2(source_state, state_json_path)

    actual_patch_path = patch_path if (patch_path and patch_path.is_file()) else None

    logger.info(
        "Evaluation finished for task=%s arm=%s: passed=%s, reward=%s, exit_code=%s, infra_skip=%s",
        task_id,
        arm,
        passed,
        reward,
        exit_code,
        infra_skip,
    )

    return EvaluationResult(
        task_id=task_id,
        arm=arm,
        passed=passed,
        reward=reward,
        exit_code=exit_code,
        patch_path=actual_patch_path,
        state_json_path=state_json_path,
        failure_reason=failure_reason,
        stats=stats,
        infra_skip=infra_skip,
        apply_failed=apply_failed,
    )

