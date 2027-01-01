"""Tests for RepoManager -- repository level operations.

Covers forking and cloning, branch creation, the push and commit helpers,
file listing and the git command wrapper (including its failure path).
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.github.repo import RepoInfo, RepoManager

NL = chr(10)


class FakeClient:
    """Records the calls the manager makes on the GitHub client."""

    def __init__(self):
        self.calls = []
        self.clones = []

    def fork_repo(self, owner, repo):
        self.calls.append(("fork_repo", owner, repo))
        return {"owner": {"login": "newowner"}, "name": repo}

    def get_repo(self, owner, repo):
        self.calls.append(("get_repo", owner, repo))
        return {
            "full_name": f"{owner}/{repo}",
            "description": "d",
            "language": "Python",
            "stargazers_count": 3,
            "topics": ["t"],
        }

    def list_org_repos(self, org, per_page=100):
        self.calls.append(("list_org_repos", org))
        return [{"full_name": f"{org}/one"}]

    def list_files(self, owner, repo, path="", ref=None):
        self.calls.append(("list_files", owner, repo, path, ref))
        return [{"name": "a.py"}]

    def get_file_contents(self, owner, repo, path, ref=None):
        self.calls.append(("get_file_contents", owner, repo, path))
        return "content"

    def create_or_update_file(self, owner, repo, path, content, message, branch, sha=None):
        self.calls.append(("create_or_update_file", owner, repo, path))
        return {"content": {"sha": "s"}}

    def create_branch(self, owner, repo, branch, from_branch="main"):
        self.calls.append(("create_branch", owner, repo, branch, from_branch))
        return {"ref": f"refs/heads/{branch}"}

    def clone(self, url, path, branch=None):
        self.clones.append((url, str(path), branch))
        return Path(path)


@pytest.fixture
def manager(tmp_path):
    return RepoManager(FakeClient(), work_dir=tmp_path)


@pytest.fixture
def git_ok(monkeypatch):
    """Make every git invocation succeed and record them."""
    calls: list = []

    def fake_run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout="deadbeef" + NL, stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


class TestForkAndClone:
    """Forking and cloning."""

    def test_fork_repo_returns_the_fork_info(self, manager):
        info = manager.fork_repo("o", "r")

        assert isinstance(info, RepoInfo)
        assert info.full_name == "newowner/r"

    def test_fork_and_clone_uses_the_fork_url(self, manager):
        path = manager.fork_and_clone("o", "r", branch="main")

        assert manager.client.clones[0][0] == "https://github.com/newowner/r.git"
        assert manager.client.clones[0][2] == "main"
        assert str(path).endswith("r")

    def test_clone_repo_derives_the_path_from_the_url(self, manager):
        path = manager.clone_repo("https://github.com/o/thing.git")

        assert path.name == "thing"
        assert manager.client.clones[0][0] == "https://github.com/o/thing.git"

    def test_clone_repo_skips_an_existing_checkout(self, manager, tmp_path):
        target = tmp_path / "existing"
        target.mkdir()
        (target / "file.txt").write_text("x", encoding="utf-8")

        result = manager.clone_repo("https://github.com/o/thing.git", target)

        assert result == target
        assert manager.client.clones == []


class TestBranchesAndPush:
    """Branch creation and pushing."""

    def test_create_branch_is_delegated(self, manager):
        result = manager.create_branch("o", "r", "feature", from_branch="dev")

        assert result == {"ref": "refs/heads/feature"}
        assert ("create_branch", "o", "r", "feature", "dev") in manager.client.calls

    def test_create_local_branch_checks_out_the_source_first(self, manager, git_ok, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()

        manager.create_local_branch(repo, "feature", from_branch="main")

        assert git_ok[0][1:] == ["checkout", "main"]
        assert git_ok[1][1:] == ["checkout", "-b", "feature"]

    def test_push_to_remote_sets_the_upstream(self, manager, git_ok, tmp_path):
        manager.push_to_remote(tmp_path, "feature")

        assert git_ok[0][1:] == ["push", "--set-upstream", "origin", "feature"]

    def test_push_to_remote_without_upstream(self, manager, git_ok, tmp_path):
        manager.push_to_remote(tmp_path, "feature", set_upstream=False)

        assert git_ok[0][1:] == ["push", "origin", "feature"]

    def test_commit_and_push_stages_everything_and_pushes(self, manager, git_ok, tmp_path):
        sha = manager.commit_and_push(tmp_path, "a message", "feature")

        assert sha == "deadbeef"
        assert git_ok[0][1:] == ["add", "-A"]
        assert git_ok[1][1:] == ["commit", "-m", "a message"]
        assert git_ok[3][1:] == ["push", "--set-upstream", "origin", "feature"]

    def test_commit_and_push_stages_the_named_files(self, manager, git_ok, tmp_path):
        manager.commit_and_push(tmp_path, "a message", "feature", files=["a.py", "b.py"])

        assert git_ok[0][1:] == ["add", "a.py"]
        assert git_ok[1][1:] == ["add", "b.py"]

    def test_commit_and_push_can_skip_the_push(self, manager, git_ok, tmp_path):
        manager.commit_and_push(tmp_path, "a message", "feature", push=False)

        assert not any(call[1] == "push" for call in git_ok)


class TestRepoInfoAndFiles:
    """Repository info and file access."""

    def test_get_repo_maps_the_api_response(self, manager):
        info = manager.get_repo("o", "r")

        assert info.full_name == "o/r"
        assert info.owner == "o"
        assert info.name == "r"
        assert info.language == "Python"
        assert info.stars == 3

    def test_list_org_repos_maps_every_repo(self, manager):
        repos = manager.list_org_repos("acme")

        assert [r.full_name for r in repos] == ["acme/one"]

    def test_list_files_is_delegated(self, manager):
        files = manager.list_files("o", "r", path="src", ref="main")

        assert files == [{"name": "a.py"}]
        assert ("list_files", "o", "r", "src", "main") in manager.client.calls

    def test_read_file_returns_the_content(self, manager):
        assert manager.read_file("o", "r", "a.py") == "content"

    def test_create_file_is_delegated(self, manager):
        manager.create_file("o", "r", "a.py", "body", "msg", "main")

        assert ("create_or_update_file", "o", "r", "a.py") in manager.client.calls


class TestGitHelpers:
    """The git command wrapper."""

    def test_a_failing_git_command_raises(self, manager, monkeypatch, tmp_path):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal: nope")

        monkeypatch.setattr(subprocess, "run", fake_run)

        with pytest.raises(RuntimeError) as excinfo:
            manager.get_current_branch(tmp_path)

        assert "git rev-parse --abbrev-ref HEAD failed" in str(excinfo.value)

    def test_current_branch_is_read(self, manager, monkeypatch, tmp_path):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 0, stdout="feature" + NL, stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)

        assert manager.get_current_branch(tmp_path) == "feature"


class TestRepoInfoParsing:
    """The RepoInfo dataclass."""

    def test_a_name_without_an_owner_is_parsed(self):
        info = RepoInfo.from_api_response({"full_name": "thing"})

        assert info.owner == ""
        assert info.name == "thing"

    def test_missing_fields_use_their_defaults(self):
        info = RepoInfo.from_api_response({})

        assert info.full_name == ""
        assert info.default_branch == "main"
        assert info.private is False
        assert info.topics == []
