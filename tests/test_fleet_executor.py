"""Tests for TaskExecutor -- the parallel task execution engine.

Covers the LLM-driven file generation, the local file writing, the test runner
detection, the commit/push/PR sequence and the batch accounting.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.fleet.executor import TaskExecutor

NL = chr(10)
FENCE = chr(96) * 3


class FakeGitHub:
    """Records the pull requests that are created."""

    def __init__(self, pr=None, error=None):
        self.prs = []
        self.pr = pr or {"number": 42, "html_url": "https://github.com/o/r/pull/42"}
        self.error = error

    def create_pull_request(self, owner, repo, title, body, head, base="main"):
        if self.error is not None:
            raise self.error
        self.prs.append({
            "owner": owner, "repo": repo, "title": title,
            "body": body, "head": head, "base": base,
        })
        return self.pr


class FakeLLM:
    """Returns a canned implementation or raises."""

    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.prompts = []

    def complete(self, messages, **kwargs):
        self.prompts.append(messages)
        if self.error is not None:
            raise self.error
        return self.response


@pytest.fixture
def git_ok(monkeypatch):
    """Make every git invocation succeed."""
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="abc123" + NL, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


class TestGenerateImplementation:
    """LLM-driven implementation generation."""

    def test_json_code_fence_is_parsed(self, tmp_path):
        payload = json.dumps({"files": [{"path": "a.py", "content": "print(1)"}]})
        llm = FakeLLM(response="Here you go:" + NL + FENCE + "json" + NL + payload + NL + FENCE)
        executor = TaskExecutor(FakeGitHub(), llm, work_dir=tmp_path)

        files = executor._generate_implementation("T1", "Fix it", "ctx", "repo")

        assert files == [{"path": "a.py", "content": "print(1)"}]

    def test_bare_json_is_parsed(self, tmp_path):
        llm = FakeLLM(response=json.dumps({"files": [{"path": "b.py", "content": "x"}]}))
        executor = TaskExecutor(FakeGitHub(), llm, work_dir=tmp_path)

        files = executor._generate_implementation("T1", "Fix it", "ctx", "repo")

        assert files == [{"path": "b.py", "content": "x"}]

    def test_an_llm_failure_yields_no_files(self, tmp_path):
        llm = FakeLLM(error=RuntimeError("model down"))
        executor = TaskExecutor(FakeGitHub(), llm, work_dir=tmp_path)

        assert executor._generate_implementation("T1", "Fix it", "ctx", "repo") == []

    def test_the_prompt_describes_the_task(self, tmp_path):
        llm = FakeLLM(response=json.dumps({"files": []}))
        executor = TaskExecutor(FakeGitHub(), llm, work_dir=tmp_path)

        executor._generate_implementation("T42", "Fix it", "some context", "repo")

        prompt = llm.prompts[0][0]["content"]
        assert "Task ID: T42" in prompt
        assert "Fix it" in prompt
        assert "some context" in prompt
        assert "repo" in prompt


class TestRunTests:
    """Test runner detection."""

    def test_no_runner_is_detected(self, tmp_path):
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        results = executor._run_tests(tmp_path)

        assert results["ran"] is False
        assert results["output"] == "No test runner detected"

    def test_pytest_is_detected_and_run(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text("[project]" + NL, encoding="utf-8")
        seen: list = []

        def fake_run(cmd, **kwargs):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        results = executor._run_tests(tmp_path)

        assert results["ran"] is True
        assert results["passed"] is True
        assert results["output"] == "ok"
        assert results["command"] == "python -m pytest -x -q --tb=short"
        assert seen[0][:3] == ["python", "-m", "pytest"]

    def test_failing_tests_are_reported(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text("[project]" + NL, encoding="utf-8")

        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="out", stderr="err")

        monkeypatch.setattr(subprocess, "run", fake_run)
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        results = executor._run_tests(tmp_path)

        assert results["ran"] is True
        assert results["passed"] is False
        assert results["output"] == "outerr"

    def test_npm_and_make_runners_are_detected(self, tmp_path, monkeypatch):
        (tmp_path / "package.json").write_text("{}", encoding="utf-8")
        (tmp_path / "Makefile").write_text("test:" + NL, encoding="utf-8")
        seen: list = []

        def fake_run(cmd, **kwargs):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        executor._run_tests(tmp_path)

        assert seen[0][:2] == ["npm", "test"]

    def test_a_missing_runner_is_skipped(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text("[project]" + NL, encoding="utf-8")

        def fake_run(cmd, **kwargs):
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(subprocess, "run", fake_run)
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        results = executor._run_tests(tmp_path)

        # The runner was detected but could not be started.
        assert results["ran"] is False
        assert results["output"] == ""

    def test_a_timeout_is_reported(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text("[project]" + NL, encoding="utf-8")

        def fake_run(cmd, **kwargs):
            raise subprocess.TimeoutExpired(cmd, 120)

        monkeypatch.setattr(subprocess, "run", fake_run)
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        results = executor._run_tests(tmp_path)

        assert results["output"] == "Tests timed out"
        assert results["timed_out"] is True

    def test_an_unexpected_error_is_reported(self, tmp_path, monkeypatch):
        (tmp_path / "pyproject.toml").write_text("[project]" + NL, encoding="utf-8")

        def fake_run(cmd, **kwargs):
            raise RuntimeError("weird")

        monkeypatch.setattr(subprocess, "run", fake_run)
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        results = executor._run_tests(tmp_path)

        assert results["output"] == "weird"


class TestExecuteTask:
    """The end-to-end single task flow."""

    def test_task_is_cloned_written_committed_and_pr_created(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM(response=json.dumps({
            "files": [{"path": "src/a.py", "content": "print(1)"}],
        }))
        executor = TaskExecutor(github, llm, work_dir=tmp_path)

        result = executor.execute_task("T1", "o/r", "Add a file")

        assert result.success is True
        assert result.files_changed == ["src/a.py"]
        assert result.pr_number == 42
        assert result.pr_url == "https://github.com/o/r/pull/42"
        assert result.branch.startswith("agent/task-T1-")
        assert (tmp_path / "r-T1" / "src" / "a.py").read_text() == "print(1)"
        assert github.prs[0]["title"].startswith("[task-T1]")

    def test_an_explicit_branch_is_used(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM(response=json.dumps({"files": [{"path": "a.py", "content": "x"}]}))
        executor = TaskExecutor(github, llm, work_dir=tmp_path)

        result = executor.execute_task("T1", "o/r", "Add a file", branch="feature/x")

        assert result.branch == "feature/x"

    def test_predefined_files_are_used(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM()
        executor = TaskExecutor(github, llm, work_dir=tmp_path)

        result = executor.execute_task(
            "T1", "o/r", "Add a file",
            files=[{"path": "given.py", "content": "y"}],
        )

        assert result.success is True
        assert result.files_changed == ["given.py"]
        assert llm.prompts == []

    def test_no_generated_files_is_an_error(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM(response=json.dumps({"files": []}))
        executor = TaskExecutor(github, llm, work_dir=tmp_path)

        result = executor.execute_task("T1", "o/r", "Add a file")

        assert result.success is False
        assert result.error == "No files generated"

    def test_an_invalid_repo_is_rejected(self, tmp_path, git_ok):
        executor = TaskExecutor(FakeGitHub(), FakeLLM(), work_dir=tmp_path)

        result = executor.execute_task("T1", "norepo", "Add a file")

        assert result.success is False
        assert result.error == "Invalid repo: norepo"

    def test_a_failing_pr_is_recorded_as_an_error(self, tmp_path, git_ok):
        github = FakeGitHub(error=RuntimeError("api down"))
        llm = FakeLLM(response=json.dumps({"files": [{"path": "a.py", "content": "x"}]}))
        executor = TaskExecutor(github, llm, work_dir=tmp_path)

        result = executor.execute_task("T1", "o/r", "Add a file")

        assert result.success is False
        assert "api down" in result.error

    def test_tests_are_run_when_enabled(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM(response=json.dumps({"files": [{"path": "a.py", "content": "x"}]}))
        executor = TaskExecutor(github, llm, work_dir=tmp_path, run_tests=True)

        result = executor.execute_task("T1", "o/r", "Add a file")

        assert result.test_results is not None
        assert result.test_results["output"] == "No test runner detected"

    def test_tests_are_skipped_when_disabled(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM(response=json.dumps({"files": [{"path": "a.py", "content": "x"}]}))
        executor = TaskExecutor(github, llm, work_dir=tmp_path, run_tests=False)

        result = executor.execute_task("T1", "o/r", "Add a file")

        assert result.test_results is None


class TestExecuteBatch:
    """Batch accounting."""

    def test_batch_counts_successes_and_failures(self, tmp_path, git_ok):
        github = FakeGitHub()
        llm = FakeLLM(response=json.dumps({"files": [{"path": "a.py", "content": "x"}]}))
        executor = TaskExecutor(github, llm, work_dir=tmp_path)
        tasks = [
            {"task_id": "T1", "repo": "o/r", "description": "one"},
            {"task_id": "T2", "repo": "broken", "description": "two"},
        ]

        batch = executor.execute_batch(tasks)

        assert batch.total == 2
        assert batch.succeeded == 1
        assert batch.failed == 1
        assert len(batch.results) == 2
        assert batch.total_duration >= 0
        assert "1/2 succeeded" in batch.summary()
