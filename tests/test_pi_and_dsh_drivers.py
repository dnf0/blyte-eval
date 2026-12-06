"""Unit tests for PiCliDriver, DshCliDriver, harness dispatch, and container parity."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import stat
import sys
import textwrap
from types import SimpleNamespace

import pytest

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.drivers import (
    DshCliDriver,
    DshCliDriverError,
    PiCliDriver,
    PiCliDriverError,
)
from lab.engine.drivers.agy_cli import CONTAINER_GUIDANCE_TEMPLATE
from lab.engine.drivers.dsh_cli import build_dsh_patch_yaml, parse_dsh_model
from lab.engine.drivers.pi_cli import _build_run_env, parse_pi_model
from lab.engine.harnesses import HarnessSpecError, build_harness, parse_harness_spec


def _task(tmp_path: Path, instruction: str = "Fix the issue.") -> TaskSpec:
    return TaskSpec(
        id="t-1",
        name="t-1",
        instruction=instruction,
        docker_image="test:latest",
        task_dir=tmp_path,
    )


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_parse_and_build_harness_dispatch_for_pi_and_dsh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert parse_harness_spec("pi") == ("pi", [])
    assert parse_harness_spec("dsh") == ("dsh", [])

    with pytest.raises(HarnessSpecError):
        parse_harness_spec("pi[fast]")
    with pytest.raises(HarnessSpecError):
        parse_harness_spec("dsh[headless]")

    fake_pi = _write_exec(tmp_path / "pi", "#!/bin/sh\nexit 0\n")
    fake_dsh = _write_exec(tmp_path / "dsh", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("PI_BIN", str(fake_pi))
    monkeypatch.setenv("DSH_BIN", str(fake_dsh))

    pi_driver = build_harness("pi", "gemini-4-neon-high")
    dsh_driver = build_harness("dsh", "gemini-4-neon-high")

    assert isinstance(pi_driver, PiCliDriver)
    assert pi_driver.harness_name == "pi"
    assert pi_driver.provides_isolated_execution is False
    assert pi_driver.provider == "google"
    assert pi_driver.model_id == "gemini-4-neon"
    assert pi_driver.thinking_level == "high"

    assert isinstance(dsh_driver, DshCliDriver)
    assert dsh_driver.harness_name == "dsh"
    assert dsh_driver.provides_isolated_execution is False
    assert dsh_driver.provider == "google"
    assert dsh_driver.model_id == "gemini-4-neon"
    assert dsh_driver.reasoning_effort == "high"
    assert dsh_driver.api_key_env == "GEMINI_API_KEY"


def test_paired_run_cli_accepts_pi_and_dsh_harnesses() -> None:
    spec = importlib.util.spec_from_file_location(
        "paired_run", Path(__file__).resolve().parent.parent / "scripts" / "paired_run.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    args = module.build_parser().parse_args(
        ["--harnesses", "agy", "blyte[folded]", "pi", "dsh", "--model", "gemini-4-neon-high"]
    )
    assert args.harnesses == ["agy", "blyte[folded]", "pi", "dsh"]
    assert args.model == "gemini-4-neon-high"


def test_missing_binaries_raise_driver_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PI_BIN", raising=False)
    monkeypatch.delenv("DSH_BIN", raising=False)
    monkeypatch.setenv("PATH", "")

    with pytest.raises(PiCliDriverError):
        PiCliDriver(model="gemini-4-neon-high")
    with pytest.raises(DshCliDriverError):
        DshCliDriver(model="gemini-4-neon-high")


@pytest.mark.parametrize(
    ("raw_model", "expected"),
    [
        ("gemini-4-neon-high", ("google", "gemini-4-neon", "high")),
        ("vertex/gemini-4-neon", ("google", "gemini-4-neon", None)),
        ("google-vertex/gemini-4-neon-minimal", ("google", "gemini-4-neon", "minimal")),
        ("anthropic/claude-opus-5-high", ("anthropic", "claude-opus-5", "high")),
        ("openai/gpt-5.4-max", ("openai", "gpt-5.4", "xhigh")),
        ("gemini-4-neon", ("google", "gemini-4-neon", None)),
        ("gemini-4-neon-off", ("google", "gemini-4-neon", "off")),
        ("claude-sonnet-5-medium", ("anthropic", "claude-sonnet-5", "medium")),
        ("gpt-5.4-low", ("openai", "gpt-5.4", "low")),
        ("o3-mini-xhigh", ("openai", "o3-mini", "xhigh")),
        ("codex-mini", ("openai", "codex-mini", None)),
        ("deepseek-reasoner", ("deepseek", "deepseek-reasoner", None)),
        ("custom-bare-model", ("google", "custom-bare-model", None)),
    ],
)
def test_parse_pi_model(
    raw_model: str, expected: tuple[str, str, str | None]
) -> None:
    assert parse_pi_model(raw_model) == expected


@pytest.mark.parametrize(
    ("raw_model", "expected"),
    [
        ("gemini-4-neon-high", ("google", "gemini-4-neon", "high", "GEMINI_API_KEY")),
        ("vertex/gemini-4-neon", ("google", "gemini-4-neon", None, "GEMINI_API_KEY")),
        (
            "anthropic/claude-opus-5-high",
            ("anthropic", "claude-opus-5", "high", "ANTHROPIC_API_KEY"),
        ),
        ("openai/gpt-5.4-max", ("openai", "gpt-5.4", "max", "OPENAI_API_KEY")),
        ("gemini-4-neon", ("google", "gemini-4-neon", None, "GEMINI_API_KEY")),
        ("claude-sonnet-5-off", ("anthropic", "claude-sonnet-5", "off", "ANTHROPIC_API_KEY")),
        ("o4-mini-minimal", ("openai", "o4-mini", "minimal", "OPENAI_API_KEY")),
        ("deepseek-chat-low", ("deepseek", "deepseek-chat", "low", "DEEPSEEK_API_KEY")),
        ("custom-bare-model", ("google", "custom-bare-model", None, "GEMINI_API_KEY")),
    ],
)
def test_parse_dsh_model(
    raw_model: str, expected: tuple[str, str, str | None, str]
) -> None:
    assert parse_dsh_model(raw_model) == expected


def test_credential_fallback_and_google_key_mapping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env_file = tmp_path / "env"
    env_file.write_text(
        textwrap.dedent(
            """\
            export GOOGLE_API_KEY="from-file-google"
            OPENAI_API_KEY='from-file-openai'
            OVERRIDE_ME=from-file
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("OVERRIDE_ME", "from-process-env")

    built = _build_run_env({}, env_file=env_file)
    assert built["GOOGLE_API_KEY"] == "from-file-google"
    assert built["GEMINI_API_KEY"] == "from-file-google"
    assert built["OPENAI_API_KEY"] == "from-file-openai"
    assert built["OVERRIDE_ME"] == "from-process-env"

    monkeypatch.setenv("GEMINI_API_KEY", "explicit-gemini")
    built_explicit = _build_run_env({}, env_file=env_file)
    assert built_explicit["GEMINI_API_KEY"] == "explicit-gemini"


def test_pi_ndjson_deduplicates_reasoning_and_prices_cache_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    argv_out = tmp_path / "argv.json"
    stub = _write_exec(
        tmp_path / "fake_pi.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path

            Path({str(argv_out)!r}).write_text(json.dumps(sys.argv[1:]), encoding="utf-8")

            events = [
                {{"type": "session", "sessionId": "pi-sess-1"}},
                {{
                    "type": "message_end",
                    "message": {{
                        "role": "user",
                        "content": [{{"type": "text", "text": "Fix the issue."}}],
                        "usage": {{"input": 99999, "output": 99999}},
                    }},
                }},
                {{
                    "type": "message_end",
                    "message": {{
                        "role": "assistant",
                        "content": [
                            {{"type": "thinking", "thinking": "Checking tests"}},
                            {{"type": "toolCall", "id": "tc1", "name": "bash", "arguments": {{}}}},
                        ],
                        "usage": {{
                            "input": 1000000,
                            "output": 100000,
                            "cacheRead": 2000000,
                            "cacheWrite": 0,
                            "reasoning": 40000,
                            "totalTokens": 3100000,
                        }},
                    }},
                }},
                {{"type": "tool_execution_start", "toolCallId": "tc1", "toolName": "bash"}},
                {{"type": "tool_execution_end", "toolCallId": "tc1", "toolName": "bash"}},
                {{
                    "type": "message_end",
                    "message": {{
                        "role": "assistant",
                        "content": [{{"type": "text", "text": "Patched and verified."}}],
                        "usage": {{
                            "input": 1337,
                            "output": 19,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "reasoning": 17,
                            "totalTokens": 1356,
                        }},
                    }},
                }},
            ]
            for ev in events:
                print(json.dumps(ev), flush=True)
            """
        ),
    )

    driver = PiCliDriver(
        model="gemini-4-neon-high",
        cli_path=str(stub),
        env_file=tmp_path / "missing-env",
    )
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=10.0)

    argv = json.loads(argv_out.read_text(encoding="utf-8"))
    assert argv[:6] == ["--provider", "google", "--model", "gemini-4-neon", "--thinking", "high"]
    for flag in (
        "--mode",
        "json",
        "-p",
        "--no-session",
        "--no-extensions",
        "--no-skills",
        "--no-prompt-templates",
        "--no-themes",
        "--no-context-files",
        "--offline",
    ):
        assert flag in argv
    assert argv[-1] == "Fix the issue."

    assert tel.success is True
    assert tel.conversation_id == "pi-sess-1"
    assert tel.raw_response == "Patched and verified."
    assert tel.input_tokens == 1_001_337
    assert tel.output_tokens == 60_002
    assert tel.thinking_tokens == 40_017
    assert tel.cached_input_tokens == 2_000_000

    expected_cost = (
        1_001_337 * 3.00
        + (60_002 + 40_017) * 15.00
        + 2_000_000 * 0.15
    ) / 1_000_000
    assert tel.cost_usd == pytest.approx(expected_cost)
    assert tel.metrics["harness"] == "pi"
    assert tel.metrics["tool_calls"] == 1
    assert tel.metrics["cached_input_tokens"] == 2_000_000
    assert tel.metrics["thinking_tokens"] == 40_017
    assert tel.metrics["cache_write_tokens"] == 0
    assert tel.metrics["cost_capped"] is False
    assert tel.metrics["clean_exit"] is True


def test_pi_timeout_preserves_partial_telemetry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    stub = _write_exec(
        tmp_path / "slow_pi.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, time
            print(json.dumps({{
                "type": "message_end",
                "message": {{
                    "role": "assistant",
                    "content": [{{"type": "text", "text": "Still working"}}],
                    "usage": {{
                        "input": 500000,
                        "output": 100000,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "reasoning": 20000,
                        "totalTokens": 600000,
                    }},
                }},
            }}), flush=True)
            time.sleep(30)
            """
        ),
    )
    driver = PiCliDriver(
        model="gemini-4-neon",
        cli_path=str(stub),
        env_file=tmp_path / "missing-env",
    )
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=0.5)

    assert tel.success is False
    assert tel.metrics["timed_out"] is True
    assert tel.metrics["clean_exit"] is False
    assert tel.input_tokens == 500_000
    assert tel.output_tokens == 80_000
    assert tel.thinking_tokens == 20_000
    assert tel.cost_usd == pytest.approx(1.50 + 1.50)
    assert tel.error_message is not None and "timeout" in tel.error_message.lower()


def test_pi_mid_stream_max_cost_termination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "0.50")
    stub = _write_exec(
        tmp_path / "expensive_pi.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, time
            for _ in range(2):
                print(json.dumps({{
                    "type": "message_end",
                    "message": {{
                        "role": "assistant",
                        "content": [{{"type": "text", "text": "Expensive step"}}],
                        "usage": {{
                            "input": 100000,
                            "output": 20000,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "reasoning": 5000,
                            "totalTokens": 120000,
                        }},
                    }},
                }}), flush=True)
            time.sleep(30)
            """
        ),
    )
    driver = PiCliDriver(
        model="gemini-4-neon-high",
        cli_path=str(stub),
        env_file=tmp_path / "missing-env",
    )
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=15.0)

    assert tel.success is False
    assert tel.metrics["cost_capped"] is True
    assert tel.metrics["clean_exit"] is False
    assert tel.cost_usd >= 0.50
    assert tel.error_message is not None and "cost cap" in tel.error_message.lower()


def test_dsh_patch_yaml_generation_with_and_without_effort() -> None:
    with_effort = build_dsh_patch_yaml(
        provider="google",
        model_id="gemini-4-neon",
        api_key_env="GEMINI_API_KEY",
        reasoning_effort="high",
    )
    assert with_effort == textwrap.dedent(
        """\
        - id: llm-pi-ai
          config:
            providers:
              google:
                apiKeyEnv: GEMINI_API_KEY
        - id: agent-default-model
          config:
            provider: google
            model: gemini-4-neon
            reasoningEffort: high
        - id: session-title-llm
          disabled: true
        - id: session-telemetry-otel
          disabled: true
        """
    )

    without_effort = build_dsh_patch_yaml(
        provider="openai",
        model_id="gpt-5.4",
        api_key_env="OPENAI_API_KEY",
        reasoning_effort=None,
    )
    assert "reasoningEffort" not in without_effort
    assert "apiKeyEnv: OPENAI_API_KEY" in without_effort
    assert "model: gpt-5.4" in without_effort
    assert "- id: session-title-llm\n  disabled: true" in without_effort
    assert "- id: session-telemetry-otel\n  disabled: true" in without_effort


def test_dsh_isolation_patch_cleanup_and_ndjson_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    capture_path = tmp_path / "dsh_capture.json"
    stub = _write_exec(
        tmp_path / "fake_dsh.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys
            from pathlib import Path

            argv = sys.argv[1:]
            patch_idx = argv.index("--patch") + 1
            patch_file = Path(argv[patch_idx])
            Path({str(capture_path)!r}).write_text(
                json.dumps({{
                    "argv": argv,
                    "dsh_home": os.environ.get("DSH_HOME"),
                    "dsh_home_exists": Path(os.environ["DSH_HOME"]).is_dir(),
                    "telemetry_mode": os.environ.get("DSH_TELEMETRY_MODE"),
                    "telemetry_disabled": os.environ.get("DSH_TELEMETRY_DISABLED"),
                    "patch_path": str(patch_file),
                    "patch_content": patch_file.read_text(encoding="utf-8"),
                }}),
                encoding="utf-8",
            )
            (Path(os.environ["DSH_HOME"]) / "session.db").write_text("temp", encoding="utf-8")

            events = [
                {{"type": "tool_call", "name": "shell"}},
                {{
                    "type": "status",
                    "phase": "step_end",
                    "turn": 1,
                    "step": 1,
                    "usage": {{
                        "inputTokens": 1000000,
                        "outputTokens": 100000,
                        "totalTokens": 1100000,
                        "cacheReadTokens": 2000000,
                    }},
                }},
                {{"type": "text", "text": "Working..."}},
                {{
                    "type": "status",
                    "phase": "step_end",
                    "turn": 1,
                    "step": 2,
                    "usage": {{
                        "inputTokens": 13788,
                        "outputTokens": 29,
                        "totalTokens": 13817,
                    }},
                }},
                {{
                    "type": "final",
                    "sessionId": "dsh-sess-42",
                    "reason": {{"kind": "completed"}},
                    "text": "All tests pass.",
                }},
            ]
            for ev in events:
                print(json.dumps(ev), flush=True)
            """
        ),
    )

    driver = DshCliDriver(
        model="gemini-4-neon-high",
        cli_path=str(stub),
        env_file=tmp_path / "missing-env",
    )
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=10.0)

    captured = json.loads(capture_path.read_text(encoding="utf-8"))
    assert captured["dsh_home_exists"] is True
    assert captured["telemetry_mode"] == "DISABLED"
    assert captured["telemetry_disabled"] == "1"
    assert not Path(captured["dsh_home"]).exists()
    assert not Path(captured["patch_path"]).exists()

    argv = captured["argv"]
    assert argv[:2] == ["--profile", "headless"]
    assert "--json" in argv
    assert "--permission-mode" in argv
    assert "danger-full-access" in argv
    assert "--approval-policy" in argv
    assert "never" in argv
    assert argv[-1] == "Fix the issue."
    assert "reasoningEffort: high" in captured["patch_content"]
    assert "apiKeyEnv: GEMINI_API_KEY" in captured["patch_content"]

    assert tel.success is True
    assert tel.conversation_id == "dsh-sess-42"
    assert tel.raw_response == "All tests pass."
    assert tel.input_tokens == 1_013_788
    assert tel.output_tokens == 100_029
    assert tel.cached_input_tokens == 2_000_000
    assert tel.thinking_tokens == 0

    expected_cost = (
        1_013_788 * 3.00
        + 100_029 * 15.00
        + 2_000_000 * 0.15
    ) / 1_000_000
    assert tel.cost_usd == pytest.approx(expected_cost)
    assert tel.metrics["harness"] == "dsh"
    assert tel.metrics["tool_calls"] == 1
    assert tel.metrics["cached_input_tokens"] == 2_000_000
    assert tel.metrics["thinking_tokens"] == 0
    assert tel.metrics["cost_capped"] is False
    assert tel.metrics["clean_exit"] is True


def test_dsh_timeout_and_max_cost_preserve_telemetry_and_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    paths_timeout = tmp_path / "timeout_paths.json"
    slow_stub = _write_exec(
        tmp_path / "slow_dsh.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys, time
            from pathlib import Path

            patch_file = sys.argv[sys.argv.index("--patch") + 1]
            Path({str(paths_timeout)!r}).write_text(
                json.dumps({{"dsh_home": os.environ["DSH_HOME"], "patch_path": patch_file}}),
                encoding="utf-8",
            )
            print(json.dumps({{
                "type": "status",
                "phase": "step_end",
                "turn": 1,
                "step": 1,
                "usage": {{"inputTokens": 500000, "outputTokens": 100000, "totalTokens": 600000}},
            }}), flush=True)
            time.sleep(30)
            """
        ),
    )
    driver = DshCliDriver(
        model="gemini-4-neon",
        cli_path=str(slow_stub),
        env_file=tmp_path / "missing-env",
    )
    tel_timeout = driver.run(_task(tmp_path), tmp_path, timeout_sec=0.5)

    assert tel_timeout.success is False
    assert tel_timeout.metrics["timed_out"] is True
    assert tel_timeout.metrics["clean_exit"] is False
    assert tel_timeout.input_tokens == 500_000
    assert tel_timeout.output_tokens == 100_000
    assert tel_timeout.cost_usd == pytest.approx(3.00)
    info_timeout = json.loads(paths_timeout.read_text(encoding="utf-8"))
    assert not Path(info_timeout["dsh_home"]).exists()
    assert not Path(info_timeout["patch_path"]).exists()

    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "0.50")
    paths_cap = tmp_path / "cap_paths.json"
    expensive_stub = _write_exec(
        tmp_path / "expensive_dsh.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, os, sys, time
            from pathlib import Path

            patch_file = sys.argv[sys.argv.index("--patch") + 1]
            Path({str(paths_cap)!r}).write_text(
                json.dumps({{"dsh_home": os.environ["DSH_HOME"], "patch_path": patch_file}}),
                encoding="utf-8",
            )
            for step in (1, 2):
                print(json.dumps({{
                    "type": "status",
                    "phase": "step_end",
                    "turn": 1,
                    "step": step,
                    "usage": {{"inputTokens": 100000, "outputTokens": 20000, "totalTokens": 120000}},
                }}), flush=True)
            time.sleep(30)
            """
        ),
    )
    cap_driver = DshCliDriver(
        model="gemini-4-neon-high",
        cli_path=str(expensive_stub),
        env_file=tmp_path / "missing-env",
    )
    tel_cap = cap_driver.run(_task(tmp_path), tmp_path, timeout_sec=15.0)

    assert tel_cap.success is False
    assert tel_cap.metrics["cost_capped"] is True
    assert tel_cap.metrics["clean_exit"] is False
    assert tel_cap.cost_usd >= 0.50
    assert tel_cap.error_message is not None and "cost cap" in tel_cap.error_message.lower()
    info_cap = json.loads(paths_cap.read_text(encoding="utf-8"))
    assert not Path(info_cap["dsh_home"]).exists()
    assert not Path(info_cap["patch_path"]).exists()


def test_dsh_non_completed_final_reason_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    stub = _write_exec(
        tmp_path / "fail_reason_dsh.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            print(json.dumps({{
                "type": "final",
                "sessionId": "dsh-err-1",
                "reason": {{"kind": "max_steps", "message": "Step limit reached"}},
                "text": "Incomplete",
            }}), flush=True)
            """
        ),
    )
    driver = DshCliDriver(
        model="gemini-4-neon",
        cli_path=str(stub),
        env_file=tmp_path / "missing-env",
    )
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=10.0)
    assert tel.success is False
    assert tel.error_message == "Step limit reached"


@pytest.mark.parametrize("harness", ["pi", "dsh"])
def test_container_bridge_and_guidance_parity(
    harness: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    workspace = tmp_path / f"ws_{harness}"
    workspace.mkdir()
    prompt_out = tmp_path / f"prompt_{harness}.txt"

    if harness == "pi":
        event = {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "ok"}],
                "usage": {"input": 10, "output": 5, "totalTokens": 15},
            },
        }
    else:
        event = {
            "type": "final",
            "sessionId": "s1",
            "reason": {"kind": "completed"},
            "text": "ok",
        }

    stub = _write_exec(
        tmp_path / f"bridge_{harness}.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path
            Path({str(prompt_out)!r}).write_text(sys.argv[-1], encoding="utf-8")
            print(json.dumps({event!r}), flush=True)
            """
        ),
    )

    driver = (
        PiCliDriver(model="gemini-4-neon", cli_path=str(stub), env_file=tmp_path / "no-env")
        if harness == "pi"
        else DshCliDriver(model="gemini-4-neon", cli_path=str(stub), env_file=tmp_path / "no-env")
    )
    container = SimpleNamespace(id="abc123def456")
    tel = driver.run(_task(tmp_path, "Solve task X."), workspace, timeout_sec=10.0, container=container)

    assert tel.success is True
    bridge = workspace / "run-in-container"
    assert bridge.is_file()
    assert os.access(bridge, os.X_OK)
    bridge_text = bridge.read_text(encoding="utf-8")
    assert 'exec docker exec -i -w /app "abc123def456" "$@"' in bridge_text

    seen_prompt = prompt_out.read_text(encoding="utf-8")
    assert CONTAINER_GUIDANCE_TEMPLATE in seen_prompt
    assert seen_prompt.startswith(CONTAINER_GUIDANCE_TEMPLATE)
    assert "Solve task X." in seen_prompt
