"""Driver for running evaluation tasks against Google Antigravity CLI (agy).

Executes agent turns using agy's non-interactive print mode with stream-json
output, enforcing wall-clock timeouts and mid-stream cost caps while providing
a plain docker exec workspace bridge script (`run-in-container`).
"""

from __future__ import annotations

import json
import logging
import math
import os
from pathlib import Path
import queue
import shutil
import stat
import subprocess
import threading
import time
from typing import Any, Optional

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.adapters.base import AgentDriver, DriverTelemetry
from lab.engine.pricing import (
    EFFORT_SUFFIXES as EFFORT_SUFFIXES,
    MODEL_PRICING as MODEL_PRICING,
    base_model_name as base_model_name,
    estimate_cost_usd as estimate_cost_usd,
    read_max_cost,
)

logger = logging.getLogger("blyte_eval.drivers.agy_cli")

DEFAULT_MODEL = "gemini-3.8-flash-high"
TERMINATE_GRACE_SEC = 5.0

CONTAINER_GUIDANCE_TEMPLATE = """
## Environment & Execution Contract
The project dependencies, compilers, and test runners reside inside the Docker container.
To run commands, tests, or builds in the project environment, use:
  `./run-in-container <command>`
Example: `./run-in-container pytest tests/`
CRITICAL: Confine all inspections, searches, and commands strictly to this workspace directory and the container. Do NOT inspect host processes, parent directories, or external repositories outside this workspace.
"""


class AgyCliDriverError(RuntimeError):
    """Raised when the agy driver fails unrecoverably."""


def _is_valid_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _extract_usage_dict(event: dict[str, Any]) -> Optional[dict[str, Any]]:
    usage = event.get("usage")
    if isinstance(usage, dict):
        return usage
    for container_key in ("step_update", "message", "result", "data"):
        nested = event.get(container_key)
        if isinstance(nested, dict) and isinstance(nested.get("usage"), dict):
            return nested["usage"]
    return None


def _parse_usage_tuple(usage: dict[str, Any]) -> tuple[int, int, int, int]:
    input_tokens = int(
        usage.get(
            "input_tokens",
            usage.get("inputTokens", usage.get("input", 0)),
        )
        or 0
    )
    output_tokens = int(
        usage.get(
            "output_tokens",
            usage.get("outputTokens", usage.get("output", 0)),
        )
        or 0
    )
    cached_tokens = int(
        usage.get(
            "cache_read_tokens",
            usage.get(
                "cache_read_input_tokens",
                usage.get(
                    "cached_tokens",
                    usage.get(
                        "cachedInputTokens",
                        usage.get(
                            "cacheReadInputTokens",
                            usage.get("cached_input_tokens", usage.get("cached", 0)),
                        ),
                    ),
                ),
            ),
        )
        or 0
    )
    thinking_tokens = int(
        usage.get(
            "thinking_tokens",
            usage.get(
                "reasoning_tokens",
                usage.get(
                    "thoughtTokens",
                    usage.get(
                        "thinkingTokens",
                        usage.get(
                            "reasoningTokens",
                            usage.get("thought_tokens", usage.get("thinking", 0)),
                        ),
                    ),
                ),
            ),
        )
        or 0
    )
    total_raw = usage.get("total_tokens", usage.get("totalTokens"))
    if (
        isinstance(total_raw, (int, float))
        and not isinstance(total_raw, bool)
        and math.isfinite(float(total_raw))
        and 0 < thinking_tokens <= output_tokens
    ):
        total_tokens = int(total_raw)
        if total_tokens in (
            input_tokens + output_tokens,
            input_tokens + cached_tokens + output_tokens,
        ):
            output_tokens -= thinking_tokens
    return input_tokens, output_tokens, cached_tokens, thinking_tokens


class _StreamAccumulator:
    """Incrementally parses NDJSON stream-json events or a single JSON object."""

    def __init__(self, model: str, initial_conversation_id: Optional[str] = None) -> None:
        self.model = model
        self.conversation_id = initial_conversation_id
        self.event_count = 0
        self.final_event: Optional[dict[str, Any]] = None
        self.final_usage: Optional[tuple[int, int, int, int]] = None
        self.final_cost_usd: Optional[float] = None
        self.inc_input = 0
        self.inc_output = 0
        self.inc_cached = 0
        self.inc_thinking = 0
        self.inc_cost_usd = 0.0
        self.reported_total_cost: Optional[float] = None
        self.text_fragments: list[str] = []
        self.stream_error: Optional[str] = None

    def feed(self, event: dict[str, Any]) -> None:
        self.event_count += 1
        event_type = str(event.get("event") or event.get("type") or "").lower()
        nested_payload = event.get(event_type) if event_type in ("result", "step_update") else None
        payload = nested_payload if isinstance(nested_payload, dict) else event

        conv_id = (
            payload.get("conversation_id")
            or payload.get("conversationId")
            or payload.get("session_id")
            or payload.get("sessionId")
            or event.get("conversation_id")
            or event.get("conversationId")
            or event.get("session_id")
            or event.get("sessionId")
        )
        if isinstance(conv_id, str) and conv_id:
            self.conversation_id = conv_id

        is_result = event_type == "result" or (
            not event_type and ("status" in payload or "response" in payload or "usage" in payload)
        )
        usage_dict = _extract_usage_dict(event)

        if is_result:
            self.final_event = payload
            if usage_dict is not None:
                self.final_usage = _parse_usage_tuple(usage_dict)
            if _is_valid_number(payload.get("total_cost_usd")):
                self.final_cost_usd = float(payload["total_cost_usd"])
            elif _is_valid_number(event.get("total_cost_usd")):
                self.final_cost_usd = float(event["total_cost_usd"])
            elif _is_valid_number(payload.get("cost_usd")):
                self.final_cost_usd = float(payload["cost_usd"])
            elif _is_valid_number(event.get("cost_usd")):
                self.final_cost_usd = float(event["cost_usd"])
            return

        if usage_dict is not None:
            in_tok, out_tok, cache_tok, think_tok = _parse_usage_tuple(usage_dict)
            self.inc_input += in_tok
            self.inc_output += out_tok
            self.inc_cached += cache_tok
            self.inc_thinking += think_tok

        if _is_valid_number(payload.get("total_cost_usd")):
            self.reported_total_cost = float(payload["total_cost_usd"])
        elif _is_valid_number(event.get("total_cost_usd")):
            self.reported_total_cost = float(event["total_cost_usd"])
        elif _is_valid_number(payload.get("cost_usd")):
            self.inc_cost_usd += float(payload["cost_usd"])
        elif _is_valid_number(event.get("cost_usd")):
            self.inc_cost_usd += float(event["cost_usd"])

        if event_type == "error" or payload.get("is_error") is True or event.get("is_error") is True:
            err = (
                payload.get("error_message")
                or payload.get("error")
                or event.get("error_message")
                or event.get("error")
                or payload.get("message")
                or event.get("message")
            )
            if err:
                self.stream_error = str(err)

        for key in ("text_delta", "delta", "response", "text"):
            val = payload.get(key)
            if isinstance(val, str) and val:
                self.text_fragments.append(val)
                break
        else:
            msg = payload.get("message")
            if isinstance(msg, dict) and isinstance(msg.get("content"), str) and msg["content"]:
                self.text_fragments.append(msg["content"])

    def current_usage(self) -> tuple[int, int, int, int]:
        if self.final_usage is not None:
            return self.final_usage
        return self.inc_input, self.inc_output, self.inc_cached, self.inc_thinking

    def current_cost_usd(self) -> float:
        if self.final_cost_usd is not None:
            return self.final_cost_usd
        if self.reported_total_cost is not None:
            return self.reported_total_cost
        if self.inc_cost_usd > 0.0:
            return self.inc_cost_usd
        in_tok, out_tok, cache_tok, think_tok = self.current_usage()
        return estimate_cost_usd(self.model, in_tok, out_tok, cache_tok, think_tok)

    def response_text(self) -> str:
        if self.final_event is not None:
            for key in ("response", "result", "text"):
                val = self.final_event.get(key)
                if isinstance(val, str):
                    return val
        return "".join(self.text_fragments)


def _terminate_process(process: subprocess.Popen[str], grace_sec: float = TERMINATE_GRACE_SEC) -> None:
    """Stop a subprocess cleanly with SIGTERM followed by SIGKILL after a grace period."""
    if process.poll() is not None:
        return
    try:
        process.terminate()
    except OSError:
        return
    try:
        process.wait(timeout=grace_sec)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=grace_sec)
        except subprocess.TimeoutExpired:
            pass


def _resolve_cli_path(candidate: Optional[str] = None) -> str:
    """Locate and validate the agy executable path."""
    if candidate:
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            raise AgyCliDriverError(f"Specified agy binary is not an executable file: {candidate}")
        return str(path)

    common_paths = [
        Path.home() / ".local/bin/agy.real",
        Path.home() / ".local/bin/agy",
        Path("/usr/local/bin/agy.real"),
        Path("/usr/local/bin/agy"),
    ]
    for p in common_paths:
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)

    which_real = shutil.which("agy.real")
    if which_real:
        return which_real

    which_agy = shutil.which("agy")
    if which_agy:
        return which_agy

    raise AgyCliDriverError("Could not locate an executable agy or agy.real binary on PATH.")


class AgyCliDriver(AgentDriver):
    """Driver executing agent sessions via the Antigravity CLI (agy)."""

    harness_name: str = "agy"
    provides_isolated_execution: bool = False

    def __init__(
        self,
        model: str = DEFAULT_MODEL,
        cli_path: Optional[str] = None,
        extra_args: Optional[list[str]] = None,
        env: Optional[dict[str, str]] = None,
        container_exec: bool = True,
    ) -> None:
        """Initialize the agy driver."""
        self.model = model
        self.cli_path = _resolve_cli_path(cli_path)
        self.extra_args = list(extra_args) if extra_args else []
        self.env = dict(env) if env else {}
        self.container_exec = container_exec

    def _setup_container_bridge(self, workspace_path: Path, container: Any) -> None:
        """Create a plain `./run-in-container` docker exec bridge script in workspace."""
        container_id = getattr(container, "id", None) or getattr(container, "name", str(container))
        script_path = workspace_path / "run-in-container"

        script_content = (
            "#!/usr/bin/env bash\n"
            "set -o pipefail\n"
            f'exec docker exec -i -w /app "{container_id}" "$@"\n'
        )
        script_path.write_text(script_content, encoding="utf-8")

        current_mode = script_path.stat().st_mode
        script_path.chmod(current_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    def _build_command(
        self,
        prompt: str,
        conversation_id: Optional[str] = None,
        timeout_sec: float = 3600.0,
        workspace_path: Optional[Path] = None,
    ) -> list[str]:
        """Construct the argv list for the agy invocation."""
        cmd = [
            self.cli_path,
            "--model",
            self.model,
            "--output-format",
            "stream-json",
            "--disable-slash-commands",
            "--dangerously-skip-permissions",
            "--print-timeout",
            f"{max(60, int(math.ceil(timeout_sec)))}s",
        ]

        if workspace_path is not None:
            cmd.extend(["--add-dir", str(workspace_path)])

        if conversation_id:
            cmd.extend(["--conversation", conversation_id])

        if self.extra_args:
            cmd.extend(self.extra_args)

        cmd.extend(["--print", prompt])
        return cmd

    def run(
        self,
        task: TaskSpec,
        workspace_path: Path,
        prompt_override: Optional[str] = None,
        conversation_id: Optional[str] = None,
        timeout_sec: float = 3600.0,
        container: Any = None,
    ) -> DriverTelemetry:
        """Execute a single agent turn using agy with streaming telemetry and caps."""
        start_time = time.monotonic()
        deadline = start_time + timeout_sec
        prompt = prompt_override or task.instruction
        max_cost = read_max_cost()

        if container is not None and self.container_exec:
            self._setup_container_bridge(workspace_path, container)
            prompt = prompt + CONTAINER_GUIDANCE_TEMPLATE

        cmd = self._build_command(
            prompt=prompt,
            conversation_id=conversation_id,
            timeout_sec=timeout_sec,
            workspace_path=workspace_path,
        )
        run_env = os.environ.copy()
        run_env.update(self.env)

        logger.info(
            "Executing agy turn (model=%s, timeout=%.1fs, conversation_id=%s)",
            self.model,
            timeout_sec,
            conversation_id,
        )

        try:
            process = subprocess.Popen(
                cmd,
                cwd=str(workspace_path),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=run_env,
            )
        except Exception as exc:
            elapsed = time.monotonic() - start_time
            logger.error("Failed to invoke agy: %s", exc)
            return DriverTelemetry(
                success=False,
                raw_response="",
                duration_seconds=elapsed,
                error_message=f"Driver execution failed: {exc}",
                conversation_id=conversation_id,
                metrics={"clean_exit": False},
            )

        line_queue: queue.Queue[Optional[str]] = queue.Queue()
        stderr_chunks: list[str] = []

        def _read_stdout() -> None:
            assert process.stdout is not None
            try:
                for line in process.stdout:
                    line_queue.put(line)
            finally:
                line_queue.put(None)

        def _read_stderr() -> None:
            assert process.stderr is not None
            stderr_chunks.append(process.stderr.read())

        stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
        stderr_thread = threading.Thread(target=_read_stderr, daemon=True)
        stdout_thread.start()
        stderr_thread.start()

        acc = _StreamAccumulator(self.model, initial_conversation_id=conversation_id)
        raw_lines: list[str] = []
        timed_out = False
        cost_capped = False
        eof = False

        while not eof:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out = True
                break
            try:
                line = line_queue.get(timeout=min(remaining, 0.25))
            except queue.Empty:
                continue
            if line is None:
                eof = True
                break
            raw_lines.append(line)
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                acc.feed(parsed)
                if max_cost is not None and acc.current_cost_usd() >= max_cost:
                    cost_capped = True
                    break

        if timed_out or cost_capped:
            _terminate_process(process)
        else:
            remaining = max(0.0, deadline - time.monotonic())
            try:
                process.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_process(process)

        stdout_thread.join(timeout=2.0)
        stderr_thread.join(timeout=2.0)

        while True:
            try:
                extra_line = line_queue.get_nowait()
            except queue.Empty:
                break
            if extra_line is None:
                break
            raw_lines.append(extra_line)
            stripped = extra_line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                acc.feed(parsed)

        stdout = "".join(raw_lines)
        stderr = "".join(stderr_chunks)
        elapsed = time.monotonic() - start_time

        if acc.event_count == 0 and stdout.strip():
            try:
                fallback = json.loads(stdout)
                if isinstance(fallback, dict):
                    acc.feed(fallback)
            except json.JSONDecodeError:
                pass

        input_tokens, output_tokens, cached_input_tokens, thinking_tokens = acc.current_usage()
        cost_usd = acc.current_cost_usd()
        response_text = acc.response_text()

        if cost_capped:
            logger.warning(
                "agy turn reached max cost cap ($%.4f >= $%.4f)",
                cost_usd,
                max_cost or 0.0,
            )
            return DriverTelemetry(
                success=False,
                raw_response=response_text or stdout,
                duration_seconds=elapsed,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
                thinking_tokens=thinking_tokens,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=(
                    f"agy turn exceeded max cost cap (${cost_usd:.4f} >= ${max_cost:.4f})"
                ),
                metrics={"cost_capped": True, "clean_exit": False},
            )

        if timed_out:
            logger.warning("agy turn exceeded timeout of %.1fs", timeout_sec)
            return DriverTelemetry(
                success=False,
                raw_response=response_text or stdout,
                duration_seconds=elapsed,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
                thinking_tokens=thinking_tokens,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=f"agy turn exceeded timeout of {timeout_sec:.1f}s",
                metrics={"timed_out": True, "clean_exit": False},
            )

        if process.returncode != 0:
            err_msg = (stderr or stdout or "").strip()
            logger.warning("agy process exited with code %d: %s", process.returncode, err_msg)
            return DriverTelemetry(
                success=False,
                raw_response=response_text or stdout,
                duration_seconds=elapsed,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
                thinking_tokens=thinking_tokens,
                cost_usd=cost_usd,
                conversation_id=acc.conversation_id,
                error_message=f"agy exited {process.returncode}: {err_msg}",
                metrics={"clean_exit": False},
            )

        if acc.event_count == 0:
            logger.warning("Failed to parse agy JSON output")
            return DriverTelemetry(
                success=False,
                raw_response=stdout,
                duration_seconds=elapsed,
                error_message="Could not parse agy output as JSON",
                conversation_id=conversation_id,
                metrics={"clean_exit": False},
            )

        data = acc.final_event or {}
        reported_duration = (
            float(data["duration_seconds"])
            if _is_valid_number(data.get("duration_seconds"))
            else elapsed
        )
        status_str = str(data.get("status", "SUCCESS")).upper()
        is_error_flag = bool(data.get("is_error"))
        success = status_str == "SUCCESS" and not is_error_flag and acc.stream_error is None
        raw_error = data.get("error_message") or data.get("error") or acc.stream_error
        error_message = (
            None
            if success
            else (
                str(raw_error)
                if raw_error
                else (response_text if response_text else f"agy exited with status {status_str}")
            )
        )

        return DriverTelemetry(
            success=success,
            raw_response=response_text,
            duration_seconds=reported_duration,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cached_input_tokens=cached_input_tokens,
            thinking_tokens=thinking_tokens,
            cost_usd=cost_usd,
            conversation_id=acc.conversation_id,
            error_message=error_message,
            metrics={"clean_exit": True, "cost_capped": False},
        )
