"""Tests for modernized AgyCliDriver, BlyteNativeDriver, BlytePairDriver, and artifact rules."""

from __future__ import annotations

import json
from pathlib import Path
import stat
import sys
import textwrap

import pytest

from lab.benchmarks.task_loader import TaskSpec
from lab.engine.adapters.base import PREEXISTING_GUIDANCE
from lab.engine.drivers.agy_cli import AgyCliDriver
from lab.engine.drivers.blyte_native import (
    BlyteNativeDriver,
    _resolve_binary,
)
from lab.engine.drivers.blyte_pair import BlytePairDriver
from lab.engine.extractor import HARNESS_ARTIFACTS


def _task(tmp_path: Path) -> TaskSpec:
    return TaskSpec(
        id="t-1",
        name="t-1",
        instruction="Fix the issue.",
        docker_image="test:latest",
        task_dir=tmp_path,
    )


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def test_agy_stream_json_ndjson_accumulates_usage_and_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    stub = _write_exec(
        tmp_path / "fake_agy.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            print(json.dumps({{"type": "assistant", "delta": "Working... ", "usage": {{"input_tokens": 1000, "output_tokens": 200}}}}), flush=True)
            print(json.dumps({{"type": "result", "status": "SUCCESS", "conversationId": "c-stream", "response": "Done!", "usage": {{"inputTokens": 1000000, "outputTokens": 100000, "cachedInputTokens": 200000, "thoughtTokens": 50000}}}}), flush=True)
            """
        ),
    )
    driver = AgyCliDriver(cli_path=str(stub), model="vertex/gemini-4-neon-high")
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=10.0)

    assert tel.success is True
    assert tel.conversation_id == "c-stream"
    assert tel.raw_response == "Done!"
    assert tel.input_tokens == 1_000_000
    assert tel.output_tokens == 100_000
    assert tel.cached_input_tokens == 200_000
    assert tel.thinking_tokens == 50_000
    assert tel.cost_usd == pytest.approx(3.00 + 15.00 * 0.15 + 0.15 * 0.2)
    assert tel.metrics["clean_exit"] is True
    assert tel.metrics["cost_capped"] is False


def test_agy_stream_json_preserves_partial_telemetry_on_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    stub = _write_exec(
        tmp_path / "slow_agy.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, time
            print(json.dumps({{"type": "turn", "usage": {{"inputTokens": 500000, "outputTokens": 100000}}}}), flush=True)
            time.sleep(30)
            """
        ),
    )
    driver = AgyCliDriver(cli_path=str(stub), model="gemini-4-neon")
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=0.5)

    assert tel.success is False
    assert tel.metrics["clean_exit"] is False
    assert tel.metrics["timed_out"] is True
    assert tel.input_tokens == 500_000
    assert tel.output_tokens == 100_000
    assert tel.cost_usd == pytest.approx(1.50 + 1.50)
    assert tel.error_message is not None and "timeout" in tel.error_message.lower()


def test_agy_stream_json_terminates_mid_stream_on_max_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "0.50")
    stub = _write_exec(
        tmp_path / "expensive_agy.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, time
            print(json.dumps({{"type": "turn", "usage": {{"inputTokens": 100000, "outputTokens": 10000}}}}), flush=True)
            print(json.dumps({{"type": "turn", "usage": {{"inputTokens": 100000, "outputTokens": 50000}}}}), flush=True)
            time.sleep(30)
            """
        ),
    )
    driver = AgyCliDriver(cli_path=str(stub), model="gemini-4-neon")
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=15.0)

    assert tel.success is False
    assert tel.metrics["cost_capped"] is True
    assert tel.metrics["clean_exit"] is False
    assert tel.cost_usd >= 0.50
    assert tel.error_message is not None and "cost cap" in tel.error_message.lower()


def test_agy_stream_json_real_nested_event_schema_and_inclusive_thinking_dedup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_EVAL_MAX_COST", raising=False)
    stub = _write_exec(
        tmp_path / "real_agy.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json
            print(json.dumps({{"event": "init", "conversation_id": "conv-real", "init": {{"model": "gemini-4-neon-high"}}}}), flush=True)
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-real", "step_index": 1, "state": "DONE", "step_type": "agent_response", "usage": {{"input_tokens": 15437, "output_tokens": 80, "thinking_tokens": 41, "cache_read_tokens": 0, "total_tokens": 15517}}}}}}), flush=True)
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-real", "step_index": 3, "state": "DONE", "step_type": "agent_response", "text_delta": "DONE\\n", "usage": {{"input_tokens": 2171, "output_tokens": 16, "thinking_tokens": 14, "cache_read_tokens": 13380, "total_tokens": 2187}}}}}}), flush=True)
            print(json.dumps({{"event": "result", "result": {{"conversation_id": "conv-real", "status": "SUCCESS", "response": "DONE\\n", "duration_seconds": 5.5, "num_turns": 1, "usage": {{"input_tokens": 17608, "output_tokens": 96, "thinking_tokens": 55, "cache_read_tokens": 13380, "total_tokens": 17704}}}}}}), flush=True)
            """
        ),
    )
    driver = AgyCliDriver(cli_path=str(stub), model="gemini-4-neon-high")
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=10.0)

    assert tel.success is True
    assert tel.conversation_id == "conv-real"
    assert tel.raw_response == "DONE\n"
    assert tel.duration_seconds == pytest.approx(5.5)
    assert tel.input_tokens == 17_608
    assert tel.output_tokens == 41
    assert tel.thinking_tokens == 55
    assert tel.cached_input_tokens == 13_380
    expected_cost = (17_608 * 3.00 + 13_380 * 0.15 + 96 * 15.00) / 1_000_000.0
    assert tel.cost_usd == pytest.approx(expected_cost)


def test_agy_stream_json_real_step_update_enforces_mid_stream_cost_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BLYTE_EVAL_MAX_COST", "0.50")
    stub = _write_exec(
        tmp_path / "real_expensive_agy.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, time
            print(json.dumps({{"event": "step_update", "step_update": {{"conversation_id": "conv-cap", "step_index": 1, "state": "DONE", "usage": {{"input_tokens": 100000, "output_tokens": 20000, "thinking_tokens": 15000, "cache_read_tokens": 0, "total_tokens": 120000}}}}}}), flush=True)
            time.sleep(30)
            """
        ),
    )
    driver = AgyCliDriver(cli_path=str(stub), model="gemini-4-neon-high")
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=15.0)

    assert tel.success is False
    assert tel.metrics["cost_capped"] is True
    assert tel.input_tokens == 100_000
    assert tel.output_tokens == 5_000
    assert tel.thinking_tokens == 15_000
    assert tel.cost_usd == pytest.approx((100_000 * 3.00 + 20_000 * 15.00) / 1_000_000.0)


def test_blyte_native_resolves_binary_from_path_before_repo_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("BLYTE_BIN", raising=False)
    (tmp_path / "bin").mkdir()
    path_bin = _write_exec(tmp_path / "bin" / "blyte", "#!/bin/sh\nexit 0\n")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))

    resolved = _resolve_binary()
    assert resolved.resolve() == path_bin.resolve()


def test_blyte_native_accepts_config_env_file_or_vertex_adc(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = _write_exec(tmp_path / "blyte", "#!/bin/sh\nexit 0\n")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)

    fake_home = tmp_path / "home_with_env"
    (fake_home / ".config" / "blyte").mkdir(parents=True)
    (fake_home / ".config" / "blyte" / "env").write_text("GEMINI_API_KEY=from-file\n")
    monkeypatch.setenv("HOME", str(fake_home))

    drv_from_file = BlyteNativeDriver(
        model="vertex/gemini-4-neon",
        blyte_bin=str(stub),
        report_dir=tmp_path / "reports1",
    )
    assert drv_from_file.model == "vertex/gemini-4-neon"

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "my-gcp-proj")
    drv_from_adc = BlyteNativeDriver(
        model="vertex/gemini-4-neon",
        blyte_bin=str(stub),
        report_dir=tmp_path / "reports2",
    )
    assert drv_from_adc.model == "vertex/gemini-4-neon"


def test_blyte_pair_uses_converse_flag_and_guards_nan_bool_cost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    report_path = tmp_path / "pair_report.json"
    argv_out = tmp_path / "pair_argv.json"
    stub = _write_exec(
        tmp_path / "fake_blyte_pair.py",
        textwrap.dedent(
            f"""\
            #!{sys.executable}
            import json, sys
            from pathlib import Path
            Path({str(argv_out)!r}).write_text(json.dumps(sys.argv[1:]))
            idx = sys.argv.index("--report")
            Path(sys.argv[idx + 1]).write_text(json.dumps({{
                "schema_version": 1,
                "status": "completed",
                "cost_usd": True,
                "usage": {{"input": 1000000, "output": 100000, "cached": 0, "thinking": 0}},
                "turns": 2
            }}))
            """
        ),
    )

    class _FakeContainer:
        id = "cnt-pair-1"

    driver = BlytePairDriver(
        model="vertex/gemini-4-neon",
        implementer_model="vertex/gemini-4-neon",
        blyte_bin=str(stub),
        report_dir=tmp_path / "pair_reports",
    )
    tel = driver.run(_task(tmp_path), tmp_path, timeout_sec=60.0, container=_FakeContainer())

    argv = json.loads(argv_out.read_text(encoding="utf-8"))
    assert "--converse" in argv
    assert "--orchestrate" not in argv
    assert tel.metrics["cost_source"] == "estimate"
    assert tel.cost_usd == pytest.approx(3.00 + 1.50)
    assert not report_path.exists()


def test_pi_and_opencode_artifacts_and_guidance_registered() -> None:
    assert ".pi/" in HARNESS_ARTIFACTS
    assert ".opencode/" in HARNESS_ARTIFACTS
    assert "opencode.json" in HARNESS_ARTIFACTS
    assert ".pi" in PREEXISTING_GUIDANCE
    assert ".opencode" in PREEXISTING_GUIDANCE
    assert "opencode.json" in PREEXISTING_GUIDANCE
