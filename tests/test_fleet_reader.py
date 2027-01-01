"""Tests for FleetReader -- parsing fleet state out of repository files.

Covers the TASKS.md table and checkbox formats (including the effort/impact
markers and malformed rows), the fleet status files, the bottle reader and
the recent-activity scan.
"""

from __future__ import annotations

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.agent import TaskPriority
from git_agent.fleet.reader import FleetReader


class FakeGitHub:
    """Records the calls the reader makes and serves canned content."""

    def __init__(self, files=None, bottles=None, org_repos=None, commits=None):
        self.files = files or {}
        self.bottles = bottles or []
        self.org_repos = org_repos or []
        self.commits = commits or {}
        self.commit_error: Exception | None = None

    def get_file_contents(self, owner, repo, path, ref=None):
        return self.files.get(path)

    def get_bottles(self, owner, repo):
        return self.bottles

    def list_org_repos(self, org, per_page=100):
        return self.org_repos

    def list_commits(self, owner, repo, per_page=10, sha=None):
        if self.commit_error is not None:
            raise self.commit_error
        return self.commits.get(repo, [])


@pytest.fixture
def reader():
    return FleetReader(FakeGitHub(), fleet_org="acme", index_repo="oracle1-index")


class TestReadTasks:
    """TASKS.md parsing."""

    def test_missing_tasks_file_returns_empty_list(self, reader):
        assert reader.read_tasks() == []

    def test_checkbox_format_parses_fields(self, reader):
        reader.github.files["TASKS.md"] = (
            "- [ ] T1 | repo1 | Fix the bug | python | critical\n"
        )

        tasks = reader.read_tasks()

        assert len(tasks) == 1
        task = tasks[0]
        assert task.id == "T1"
        assert task.repo == "repo1"
        assert task.task == "Fix the bug"
        assert task.skills == ["python"]
        assert task.priority == TaskPriority.CRITICAL
        assert task.effort == "medium"
        assert task.impact == "medium"

    def test_effort_and_impact_markers_are_read(self, reader):
        reader.github.files["TASKS.md"] = (
            "- [ ] T1 | repo1 | Fix the bug effort:low impact:high | python | critical\n"
            "- [ ] T2 | repo2 | Another task effort:high impact:low | docs | low\n"
        )

        tasks = reader.read_tasks()

        assert tasks[0].effort == "low"
        assert tasks[0].impact == "high"
        assert tasks[1].effort == "high"
        assert tasks[1].impact == "low"

    def test_completed_and_unrecognised_lines_are_skipped(self, reader):
        reader.github.files["TASKS.md"] = (
            "- [x] T9 | repo9 | already done | python | low\n"
            "- just a bullet\n"
            "- [ ]\n"
            "- [ ] T1 | repo1 | Real task | python | high\n"
        )

        tasks = reader.read_tasks()

        assert [t.id for t in tasks] == ["T1"]

    def test_task_without_skills_defaults_to_medium_priority(self, reader):
        reader.github.files["TASKS.md"] = "- [ ] T1 | repo1 | Only a description\n"

        tasks = reader.read_tasks()

        assert tasks[0].skills == []
        assert tasks[0].priority == TaskPriority.MEDIUM

    def test_table_format_parses_rows(self, reader):
        reader.github.files["TASKS.md"] = (
            "| ID | Repo | Task | Skills | Priority |\n"
            "|----|------|------|--------|----------|\n"
            "| T1 | repo1 | Fix bug | python | critical |\n"
        )

        tasks = reader.read_tasks()

        assert len(tasks) == 1
        assert tasks[0].id == "T1"
        assert tasks[0].repo == "repo1"
        assert tasks[0].task == "Fix bug"
        assert tasks[0].skills == ["python"]
        assert tasks[0].priority == TaskPriority.CRITICAL

    def test_table_rows_without_a_task_are_skipped(self, reader):
        reader.github.files["TASKS.md"] = (
            "| ID | Repo | Task | Skills | Priority |\n"
            "|----|------|------|--------|----------|\n"
            "| T1 | repo1 | Fix bug | python | critical |\n"
            "| T2 | repo2 |  | docs | low |\n"
            "| broken | row |\n"
            "plain text line\n"
        )

        tasks = reader.read_tasks()

        assert [t.id for t in tasks] == ["T1"]

    def test_unknown_priority_falls_back_to_medium(self, reader):
        reader.github.files["TASKS.md"] = (
            "| ID | Repo | Task | Skills | Priority |\n"
            "|----|------|------|--------|----------|\n"
            "| T1 | repo1 | Fix bug | python | bananas |\n"
        )

        assert reader.read_tasks()[0].priority == TaskPriority.MEDIUM


class TestReadBottles:
    """Bottle reading."""

    def test_read_bottles_uses_the_default_repo(self, reader):
        reader.github.bottles = [{
            "title": "hello",
            "content": "**From:** Agent A\n**Time:** 2025-01-01T00:00:00Z\n\nbody",
            "path": "message-in-a-bottle/hello.md",
        }]

        bottles = reader.read_bottles()

        assert len(bottles) == 1
        assert bottles[0].title == "hello"
        assert bottles[0].sender == "Agent A"
        assert bottles[0].timestamp == "2025-01-01T00:00:00Z"
        assert bottles[0].path == "message-in-a-bottle/hello.md"

    def test_read_bottles_from_a_named_repo(self, reader):
        reader.github.bottles = []

        assert reader.read_bottles("other-repo") == []


class TestFleetStatus:
    """THE-FLEET.md and STATUS.md parsing."""

    def test_status_files_are_parsed(self, reader):
        reader.github.files["THE-FLEET.md"] = (
            "## Agent A\n\nStage: pilot\nActive Tasks: 3\n\n"
            "## Agent B\n\nStage: seed\n"
        )
        reader.github.files["STATUS.md"] = (
            "Total PRs: 12\nLast Activity: 2025-01-02\n"
        )

        status = reader.read_fleet_status()

        assert status.active_tasks == 3
        assert status.total_prs == 12
        assert status.last_activity == "2025-01-02"
        assert [a["name"] for a in status.agents] == ["Agent A", "Agent B"]
        assert status.agents[0]["stage"] == "pilot"
        assert status.agents[0]["active_tasks"] == 3
        assert status.agents[1]["stage"] == "seed"

    def test_status_without_files_is_empty(self, reader):
        status = reader.read_fleet_status()

        assert status.agents == []
        assert status.active_tasks == 0
        assert status.total_prs == 0


class TestOrgReposAndActivity:
    """Organisation repositories and recent activity."""

    def test_list_org_repos_maps_metadata(self, reader):
        reader.github.org_repos = [{
            "full_name": "acme/thing",
            "description": "A thing",
            "language": "Python",
            "stargazers_count": 12,
            "updated_at": "2025-01-01",
            "topics": ["fleet"],
            "private": True,
        }]

        repos = reader.list_org_repos()

        assert repos[0].full_name == "acme/thing"
        assert repos[0].language == "Python"
        assert repos[0].stars == 12
        assert repos[0].topics == ["fleet"]
        assert repos[0].private is True

    def test_check_recent_activity_only_reports_recent_commits(self, reader):
        now = datetime.now(UTC)
        recent = (now - timedelta(days=1)).isoformat()
        old = (now - timedelta(days=60)).isoformat()
        reader.github.org_repos = [{"full_name": "acme/thing"}, {"full_name": "broken"}]
        reader.github.commits = {"thing": [
            {"sha": "s1", "commit": {"message": "first\nbody", "author": {
                "date": recent, "name": "Ada"}}},
            {"sha": "s2", "commit": {"message": "old", "author": {
                "date": old, "name": "Bob"}}},
        ]}

        activity = reader.check_recent_activity(days=7)

        assert len(activity) == 1
        assert activity[0]["repo"] == "acme/thing"
        assert activity[0]["sha"] == "s1"
        assert activity[0]["message"] == "first"
        assert activity[0]["author"] == "Ada"

    def test_commit_failures_are_swallowed(self, reader):
        reader.github.org_repos = [{"full_name": "acme/thing"}]
        reader.github.commit_error = RuntimeError("api down")

        assert reader.check_recent_activity() == []
