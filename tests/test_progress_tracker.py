"""Tests for Universal Progress Tracker across evaluation runs."""

from __future__ import annotations

from pathlib import Path
import subprocess

from lab.engine.budget_policy import BudgetPolicy
from lab.engine.progress_tracker import ProgressTracker


def test_progress_tracker_detects_git_commit(tmp_path: Path) -> None:
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@test.local"], cwd=repo_dir, check=True)

    file1 = repo_dir / "README.md"
    file1.write_text("initial", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    base_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()

    policy = BudgetPolicy(base_timeout_sec=900, lease_extension_sec=1200)
    tracker = ProgressTracker(
        policy=policy, workspace_path=repo_dir, arm="vanilla", last_commit=base_commit
    )

    advanced, reason = tracker.poll_for_progress()
    assert not advanced
    assert policy.extensions_granted_count == 0

    code_file = repo_dir / "solution.py"
    code_file.write_text("def solve(): pass", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(
        ["git", "commit", "-m", "feat: add solution skeleton"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    advanced, reason = tracker.poll_for_progress()
    assert advanced
    assert "New git commit" in reason
    assert policy.extensions_granted_count == 1
    assert policy.milestones_completed == 1
