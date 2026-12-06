"""Base interfaces and data structures for execution adapters and agent drivers."""

from __future__ import annotations

import abc
from dataclasses import dataclass, field
import logging
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable, Dict, Optional

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.approval import resolve_next_turn_prompt
from lab.engine.pricing import read_max_cost

logger = logging.getLogger("blyte_eval.adapters")

PREEXISTING_GUIDANCE = (
    "AGENTS.md",
    "GEMINI.md",
    "CLAUDE.md",
    ".cursorrules",
    ".windsurfrules",
    ".pi",
    ".opencode",
    "opencode.json",
)


def _hide_from_git(workspace_path: Path, removed: list[str]) -> None:
    """Keep stripped guidance stripped. Marks the tracked copies skip-worktree, so the deletion
    is not part of the agent's diff and `git checkout -- AGENTS.md` cannot bring the file back
    (offload v2, 2026-09-28: Sonnet restored AGENTS.md with git checkout in some runs)."""
    if not removed or not (workspace_path / ".git").exists():
        return
    try:
        listed = subprocess.run(
            ["git", "-C", str(workspace_path), "ls-files", "-z", "--", *removed],
            capture_output=True,
            check=True,
        ).stdout.split(b"\0")
        tracked = [p.decode() for p in listed if p]
        if tracked:
            subprocess.run(
                ["git", "-C", str(workspace_path), "update-index", "--skip-worktree", "--", *tracked],
                capture_output=True,
                check=True,
            )
    except (OSError, subprocess.CalledProcessError) as err:
        logger.warning("Could not hide stripped guidance from git in %s: %s", workspace_path, err)


def strip_preexisting_guidance(workspace_path: Path) -> list[str]:
    """Remove guidance files and directories the task repo ships. Returns what was removed."""
    removed: list[str] = []
    for entry in PREEXISTING_GUIDANCE:
        target = workspace_path / entry
        if target.is_file() or target.is_symlink():
            try:
                target.unlink()
                removed.append(entry)
            except OSError as err:
                logger.warning("Failed to remove %s: %s", target, err)
        elif target.is_dir():
            try:
                shutil.rmtree(target)
                removed.append(entry)
            except OSError as err:
                logger.warning("Failed to remove %s: %s", target, err)

    skills_dir = workspace_path / ".agents" / "skills"
    if skills_dir.is_dir():
        try:
            shutil.rmtree(skills_dir)
            removed.append(".agents/skills")
        except OSError as err:
            logger.warning("Failed to remove %s: %s", skills_dir, err)
    _hide_from_git(workspace_path, removed)
    return removed

# Returns the currently granted budget in seconds, after polling for progress.
BudgetHook = Callable[[], float]


@dataclass
class DriverTelemetry:
    """Outcome and telemetry metrics from a single driver invocation turn."""

    success: bool
    raw_response: str
    duration_seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    #: Input tokens served from the provider's prompt cache (billed at the cached rate).
    cached_input_tokens: int = 0
    #: Hidden reasoning tokens (billed as output).
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    conversation_id: Optional[str] = None
    error_message: Optional[str] = None
    #: Harness-reported diagnostics for this invocation (merged into the result's provenance).
    metrics: Dict[str, Any] = field(default_factory=dict)



@dataclass
class TaskRunResult:
    """Outcome and telemetry metrics for a complete task execution run."""

    task_id: str
    harness_name: str
    success: bool
    duration_seconds: float
    input_tokens: int = 0
    output_tokens: int = 0
    #: Input tokens served from the provider's prompt cache (billed at the cached rate).
    cached_input_tokens: int = 0
    #: Hidden reasoning tokens (billed as output).
    thinking_tokens: int = 0
    cost_usd: float = 0.0
    error_message: Optional[str] = None
    turns: int = 0
    reward: Optional[float] = None
    # Arm-specific provenance (e.g. which state engine or skill set actually ran).
    provenance: Dict[str, Any] = field(default_factory=dict)


class AgentDriver(abc.ABC):
    """Abstract driver interface communicating with an underlying agent runtime.

    `container` is the sandbox the evaluation runs in, when one exists. Drivers
    that execute the agent inside the sandbox must use it; drivers that execute
    on the host operate on `workspace_path`, which the runner bind-mounts into
    the container so both views refer to the same files.
    """

    #: Name of the execution plane this driver drives (the baseline harness).
    #: The evaluation is a paired comparison of harness vs harness+layer, so a
    #: result is meaningless without knowing which harness produced it.
    harness_name: str = "unknown"

    @property
    def harness_model(self) -> Optional[str]:
        """Model the harness was configured with, when the driver knows it."""
        return getattr(self, "model", None)

    #: Whether this driver can confine the agent's command execution to the
    #: sandbox. False means the agent keeps a host shell and can therefore reach
    #: the Docker daemon and the task directory -- including the held-out tests.
    #: Runs from such a driver are recorded as not isolated rather than being
    #: quietly presented alongside isolated ones.
    provides_isolated_execution: bool = False

    @abc.abstractmethod
    def run(
        self,
        task: TaskSpec,
        workspace_path: Path,
        prompt_override: Optional[str] = None,
        conversation_id: Optional[str] = None,
        timeout_sec: float = 3600.0,
        container: Any = None,
    ) -> DriverTelemetry:
        """Run an agent session or turn within the target workspace."""


class AgentAdapter(abc.ABC):
    """Abstract evaluation adapter configuring workspace guidance and managing turns."""

    @property
    @abc.abstractmethod
    def name(self) -> str:
        """Name of the evaluation arm."""

    @abc.abstractmethod
    def execute(
        self,
        workspace_path: Path,
        task: TaskSpec,
        driver: AgentDriver,
        timeout_sec: Optional[float] = None,
        container: Any = None,
        budget_hook: Optional[BudgetHook] = None,
        recorder: Any = None,
    ) -> TaskRunResult:
        """Execute a task in the given workspace using the provided driver."""


def is_transient_stream_interruption(error_msg: Optional[str]) -> bool:
    """Classify whether an error string represents a transient API transport interruption."""
    if not error_msg:
        return False
    lower = error_msg.lower()
    return any(
        phrase in lower
        for phrase in (
            "stream was interrupted",
            "stream interrupted",
            "connection reset",
            "deadline exceeded",
            "socket closed",
            "broken pipe",
            "transport error",
            "service unavailable",
            "http 503",
            "status 503",
            "503 service unavailable",
        )
    )


class TurnBasedAdapter(AgentAdapter):
    """Base template adapter managing bounded turn execution and mechanical approval."""

    # Loop-breaker, NOT a budget. Per the design spec a run halts when the agent
    # signals completion or exhausts its progress-earned time budget; this only
    # stops a pathological agent from spinning forever. Set high enough that it
    # does not bind on real work, and raise it rather than letting it decide runs.
    max_turns: int = 50
    max_stream_retries: int = 5

    def __init__(self, max_turns: int = 50, max_stream_retries: int = 5) -> None:
        self.max_turns = max_turns
        self.max_stream_retries = max_stream_retries

    @abc.abstractmethod
    def prepare_workspace(self, workspace_path: Path) -> None:
        """Configure or sanitize workspace prior to agent invocation."""

    def get_initial_prompt(self, task: TaskSpec) -> str:
        """Provide the bare task instruction prompt."""
        return task.instruction

    def get_provenance(self) -> Dict[str, Any]:
        """Report arm-specific facts about how this run was actually configured."""
        return {}

    def execute(
        self,
        workspace_path: Path,
        task: TaskSpec,
        driver: AgentDriver,
        timeout_sec: Optional[float] = None,
        container: Any = None,
        budget_hook: Optional[BudgetHook] = None,
        recorder: Any = None,
    ) -> TaskRunResult:
        """Execute task across sequential turns with monotonic timeout and cost caps."""
        self.prepare_workspace(workspace_path)

        budget = timeout_sec or task.agent_timeout_sec or 3600.0
        max_cost = read_max_cost()
        run_start = time.monotonic()
        duration = 0.0
        input_tokens = 0
        output_tokens = 0
        cached_input_tokens = 0
        thinking_tokens = 0
        cost_usd = 0.0
        turns = 0
        conversation_id: Optional[str] = None
        current_prompt: Optional[str] = self.get_initial_prompt(task)
        error_msg: Optional[str] = None
        last_response = ""

        completed_cleanly = False
        stream_retries = 0
        metrics: Dict[str, Any] = {}
        for _ in range(self.max_turns):
            elapsed = max(duration, time.monotonic() - run_start)
            if elapsed >= budget:
                error_msg = f"Timed out after {elapsed:.1f}s (budget: {budget:.1f}s)"
                break
            if max_cost is not None and cost_usd >= max_cost:
                metrics["cost_capped"] = True
                error_msg = f"Cost cap exceeded (${cost_usd:.4f} >= ${max_cost:.4f})"
                break

            turn_timeout = max(0.0, budget - elapsed)
            telemetry = driver.run(
                task=task,
                workspace_path=workspace_path,
                prompt_override=current_prompt,
                conversation_id=conversation_id,
                timeout_sec=turn_timeout,
                container=container,
            )

            if recorder is not None:
                recorder.record_turn(
                    phase="implementation", prompt=current_prompt, telemetry=telemetry
                )

            duration += telemetry.duration_seconds
            input_tokens += telemetry.input_tokens
            output_tokens += telemetry.output_tokens
            cached_input_tokens += telemetry.cached_input_tokens
            thinking_tokens += telemetry.thinking_tokens
            cost_usd += telemetry.cost_usd
            turns += 1
            conversation_id = telemetry.conversation_id or conversation_id
            last_response = telemetry.raw_response
            metrics.update(telemetry.metrics)

            if budget_hook is not None:
                budget = max(budget, budget_hook())

            if telemetry.metrics.get("cost_capped"):
                metrics["cost_capped"] = True
                error_msg = telemetry.error_message or (
                    f"Cost cap exceeded (${cost_usd:.4f})"
                )
                break

            if max_cost is not None and cost_usd >= max_cost:
                metrics["cost_capped"] = True

            if not telemetry.success:
                elapsed_after = max(duration, time.monotonic() - run_start)
                if (
                    is_transient_stream_interruption(telemetry.error_message)
                    and stream_retries < self.max_stream_retries
                    and elapsed_after < budget
                    and not metrics.get("cost_capped")
                ):
                    stream_retries += 1
                    target_desc = (
                        f"conversation {conversation_id}"
                        if conversation_id is not None
                        else "turn with initial task prompt"
                    )
                    logger.warning(
                        "Turn encountered transient stream interruption (retry %d/%d): %s. "
                        "Resuming %s (budget remaining: %.1fs)",
                        stream_retries,
                        self.max_stream_retries,
                        telemetry.error_message,
                        target_desc,
                        budget - elapsed_after,
                    )
                    if conversation_id is not None:
                        current_prompt = (
                            "The stream was interrupted. Please continue the task where you left off."
                        )
                    else:
                        current_prompt = current_prompt or self.get_initial_prompt(task)
                    continue

                error_msg = telemetry.error_message or "Agent turn failed"
                break

            next_prompt = resolve_next_turn_prompt(last_response)
            if next_prompt is None:
                completed_cleanly = True
                break

            if max_cost is not None and cost_usd >= max_cost:
                metrics["cost_capped"] = True
                error_msg = f"Cost cap exceeded (${cost_usd:.4f} >= ${max_cost:.4f})"
                break

            current_prompt = next_prompt
        else:
            if error_msg is None and not completed_cleanly:
                error_msg = f"Exhausted maximum turns ({self.max_turns}) without completion"

        success = error_msg is None and completed_cleanly
        return TaskRunResult(
            task_id=task.id,
            harness_name=self.name,
            success=success,
            duration_seconds=duration,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            thinking_tokens=thinking_tokens,
            cost_usd=cost_usd,
            error_message=error_msg,
            turns=turns,
            provenance={**self.get_provenance(), **metrics},
        )
