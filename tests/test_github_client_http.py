"""HTTP-layer tests for GitHubAPIClient.

The client is driven through urllib.request.urlopen so the URL, method,
headers and body it would send are asserted, along with the errors it raises
for each GitHub failure mode and the pagination/caching behaviour.
"""

from __future__ import annotations

import base64
import io
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.github.client import (
    GitHubAPIClient,
    GitHubError,
    GitHubNotFoundError,
    GitHubRateLimitError,
)


class FakeResponse:
    """Minimal stand-in for an http.client.HTTPResponse."""

    def __init__(self, body: bytes = b"", headers: dict | None = None) -> None:
        self._body = body
        self.headers = headers or {}

    def read(self) -> bytes:
        return self._body


def http_error(code: int, body: str = "boom") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(
        url="https://api.github.com",
        code=code,
        msg="error",
        hdrs={},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def install_urlopen(monkeypatch: pytest.MonkeyPatch, *results: Any) -> list:
    """Patch urllib.request.urlopen with a scripted sequence of results."""
    queue = list(results)
    captured: list = []

    def fake_urlopen(req, timeout=None):
        captured.append(req)
        if not queue:
            raise AssertionError("urlopen called more times than scripted")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    return captured


def json_response(payload: Any, headers: dict | None = None) -> FakeResponse:
    return FakeResponse(json.dumps(payload).encode("utf-8"), headers)


def header(req: urllib.request.Request, name: str) -> str | None:
    lowered = {k.lower(): v for k, v in req.headers.items()}
    return lowered.get(name.lower())


def make_client(**kwargs) -> GitHubAPIClient:
    kwargs.setdefault("token", "ghp_token")
    return GitHubAPIClient(**kwargs)


class TestGitHubRequest:
    """The request that is sent to the GitHub API."""

    def test_get_repo_sends_authenticated_request(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"full_name": "o/r"}))
        client = make_client()

        result = client.get_repo("o", "r")

        assert result == {"full_name": "o/r"}
        req = captured[0]
        assert req.full_url == "https://api.github.com/repos/o/r"
        assert req.get_method() == "GET"
        assert header(req, "authorization") == "Bearer ghp_token"
        assert header(req, "accept") == "application/vnd.github+json"
        assert header(req, "x-github-api-version") == "2022-11-28"
        assert header(req, "user-agent") == "git-agent/0.1.0"

    def test_custom_api_base_is_used(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({}))
        client = make_client(api_base="https://ghe.example.com/api/v3/")

        client.get_repo("o", "r")

        assert captured[0].full_url == "https://ghe.example.com/api/v3/repos/o/r"

    def test_request_body_is_json_with_content_type(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"number": 7}))
        client = make_client()

        client.create_pull_request("o", "r", "title", "body", "feature", "main")

        req = captured[0]
        assert req.get_method() == "POST"
        assert req.full_url == "https://api.github.com/repos/o/r/pulls"
        assert header(req, "content-type") == "application/json"
        payload = json.loads(req.data.decode("utf-8"))
        assert payload == {
            "title": "title",
            "body": "body",
            "head": "feature",
            "base": "main",
        }

    def test_empty_response_body_yields_empty_dict(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(b""))
        client = make_client()

        assert client.get_repo("o", "r") == {}

    def test_query_parameters_are_appended(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([]))
        client = make_client()

        client.list_commits("o", "r", per_page=5, sha="abc123")

        assert captured[0].full_url == (
            "https://api.github.com/repos/o/r/commits?per_page=5&sha=abc123"
        )

    def test_none_valued_parameters_are_dropped(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([]))
        client = make_client()

        client.list_commits("o", "r", sha=None)

        assert captured[0].full_url == "https://api.github.com/repos/o/r/commits?per_page=10"

    def test_rate_limit_headers_are_tracked(self, monkeypatch):
        install_urlopen(monkeypatch, json_response({}, headers={
            "X-RateLimit-Limit": "5000",
            "X-RateLimit-Remaining": "4321",
            "X-RateLimit-Reset": "1700000000",
            "X-RateLimit-Used": "679",
        }))
        client = make_client()

        client.get_repo("o", "r")

        limit = client.rate_limit
        assert limit.limit == 5000
        assert limit.remaining == 4321
        assert limit.reset == 1700000000
        assert limit.used == 679

    def test_custom_headers_are_merged(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({}))
        client = make_client()

        client._request("GET", "/x", headers={"X-Custom": "yes"})

        assert header(captured[0], "x-custom") == "yes"


class TestGitHubErrors:
    """The error raised for each GitHub failure mode."""

    def test_404_raises_not_found(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(404, "no such repo"))
        client = make_client()

        with pytest.raises(GitHubNotFoundError) as excinfo:
            client.get_repo("o", "missing")

        assert excinfo.value.status_code == 404
        assert "Not found: /repos/o/missing" in str(excinfo.value)

    def test_403_rate_limit_raises_rate_limit_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(403, "API rate limit exceeded"))
        client = make_client()

        with pytest.raises(GitHubRateLimitError) as excinfo:
            client.get_repo("o", "r")

        assert excinfo.value.status_code == 403

    def test_422_raises_github_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(422, "validation failed"))
        client = make_client()

        with pytest.raises(GitHubError) as excinfo:
            client.get_repo("o", "r")

        assert "HTTP 422 for GET /repos/o/r" in str(excinfo.value)
        assert excinfo.value.status_code == 422

    def test_500_is_retried_then_raises(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch, http_error(500, "server"), http_error(500, "server"),
        )
        client = make_client(max_retries=2)

        with pytest.raises(GitHubError) as excinfo:
            client.get_repo("o", "r")

        assert "HTTP 500" in str(excinfo.value)
        assert len(captured) == 2

    def test_500_is_retried_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch, http_error(500, "server"), json_response({"ok": True}),
        )
        client = make_client(max_retries=3)

        assert client.get_repo("o", "r") == {"ok": True}
        assert len(captured) == 2

    def test_url_error_is_retried_then_raises(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch,
            urllib.error.URLError("refused"),
            urllib.error.URLError("refused"),
        )
        client = make_client(max_retries=2)

        with pytest.raises(GitHubError) as excinfo:
            client.get_repo("o", "r")

        assert "URL error for /repos/o/r" in str(excinfo.value)
        assert len(captured) == 2

    def test_unexpected_error_raises_github_error(self, monkeypatch):
        install_urlopen(monkeypatch, ValueError("odd"))
        client = make_client()

        with pytest.raises(GitHubError) as excinfo:
            client.get_repo("o", "r")

        assert "Request failed for /repos/o/r" in str(excinfo.value)

    def test_exhausted_rate_limit_waits_before_the_request(self, monkeypatch):
        slept: list[float] = []
        captured = install_urlopen(monkeypatch, json_response({}))
        monkeypatch.setattr(time, "sleep", lambda seconds: slept.append(seconds))
        client = make_client()
        client._rate_limit.remaining = 0
        client._rate_limit.reset = int(time.time()) + 3600

        client.get_repo("o", "r")

        assert slept == [60]
        assert len(captured) == 1


class TestGitHubFileOperations:
    """File reading and writing."""

    def test_get_file_contents_decodes_base64(self, monkeypatch):
        install_urlopen(monkeypatch, json_response({
            "encoding": "base64",
            "content": base64.b64encode(b"hello world").decode("utf-8"),
        }))
        client = make_client()

        assert client.get_file_contents("o", "r", "README.md") == "hello world"

    def test_get_file_contents_returns_plain_content(self, monkeypatch):
        install_urlopen(monkeypatch, json_response({
            "encoding": "utf-8",
            "content": "plain text",
        }))
        client = make_client()

        assert client.get_file_contents("o", "r", "README.md") == "plain text"

    def test_get_file_contents_none_when_missing(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(404, "nope"))
        client = make_client()

        assert client.get_file_contents("o", "r", "missing.md") is None

    def test_get_file_contents_none_on_other_errors(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(500, "boom"))
        client = make_client(max_retries=1)

        assert client.get_file_contents("o", "r", "README.md") is None

    def test_get_file_passes_ref(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({}))
        client = make_client()

        client.get_file("o", "r", "a.py", ref="main")

        assert captured[0].full_url == "https://api.github.com/repos/o/r/contents/a.py?ref=main"

    def test_create_or_update_file_encodes_content(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"content": {"sha": "s"}}))
        client = make_client()

        client.create_or_update_file("o", "r", "a.py", "print(1)", "msg", "feature")

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["message"] == "msg"
        assert payload["branch"] == "feature"
        assert base64.b64decode(payload["content"]).decode("utf-8") == "print(1)"
        assert "sha" not in payload

    def test_create_or_update_file_includes_sha_for_updates(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({}))
        client = make_client()

        client.create_or_update_file("o", "r", "a.py", "x", "msg", "feature", sha="oldsha")

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["sha"] == "oldsha"

    def test_list_files_passes_path_and_ref(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([]))
        client = make_client()

        client.list_files("o", "r", path="src", ref="dev")

        assert captured[0].full_url == (
            "https://api.github.com/repos/o/r/contents/src?ref=dev"
        )


class TestGitHubPaginationAndCache:
    """Pagination, caching and cache invalidation."""

    def test_list_org_repos_is_cached(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([{"full_name": "o/r"}]))
        client = make_client()

        first = client.list_org_repos("acme")
        second = client.list_org_repos("acme")

        assert first == second == [{"full_name": "o/r"}]
        assert len(captured) == 1

    def test_fork_repo_invalidates_the_org_repo_cache(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch,
            json_response([{"full_name": "o/r"}]),
            json_response({"full_name": "new/r"}),
            json_response([{"full_name": "o/r2"}]),
        )
        client = make_client()

        client.list_org_repos("acme")
        client.fork_repo("o", "r")
        client.list_org_repos("acme")

        assert captured[1].get_method() == "POST"
        assert captured[1].full_url == "https://api.github.com/repos/o/r/forks"
        assert len(captured) == 3

    def test_pagination_stops_on_a_short_page(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([{"full_name": "o/r"}]))
        client = make_client()

        repos = client.list_org_repos("acme", per_page=100)

        assert repos == [{"full_name": "o/r"}]
        assert "page=1" in captured[0].full_url
        assert "per_page=100" in captured[0].full_url

    def test_list_pull_requests_passes_state(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([{"number": 1}]))
        client = make_client()

        prs = client.list_pull_requests("o", "r", state="closed")

        assert prs == [{"number": 1}]
        assert "state=closed" in captured[0].full_url

    def test_list_issues_passes_state(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([{"number": 2}]))
        client = make_client()

        issues = client.list_issues("o", "r", state="all")

        assert issues == [{"number": 2}]
        assert "state=all" in captured[0].full_url

    def test_list_branches_paginates(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response([{"name": "main"}]))
        client = make_client()

        branches = client.list_branches("o", "r")

        assert branches == [{"name": "main"}]
        assert captured[0].full_url.startswith(
            "https://api.github.com/repos/o/r/branches?"
        )

    def test_invalidate_cache_by_pattern(self, monkeypatch):
        install_urlopen(monkeypatch, json_response([]))
        client = make_client()
        client._cache_set("org_repos:acme", [1])
        client._cache_set("repos:o/r", [2])

        removed = client.invalidate_cache("org_repos")

        assert removed == 1
        assert "repos:o/r" in client._cache

    def test_invalidate_cache_all(self):
        client = make_client()
        client._cache_set("a", 1)
        client._cache_set("b", 2)

        removed = client.invalidate_cache()

        assert removed == 2
        assert client._cache == {}


class TestGitHubBranchesAndPush:
    """Branch creation and multi-file pushes."""

    def test_create_branch_uses_the_source_sha(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch,
            json_response({"object": {"sha": "basesha"}}),
            json_response({"ref": "refs/heads/feature"}),
        )
        client = make_client()

        client.create_branch("o", "r", "feature", from_branch="main")

        assert captured[0].full_url == (
            "https://api.github.com/repos/o/r/git/ref/heads/main"
        )
        assert captured[1].full_url == "https://api.github.com/repos/o/r/git/refs"
        payload = json.loads(captured[1].data.decode("utf-8"))
        assert payload == {"ref": "refs/heads/feature", "sha": "basesha"}

    def test_push_files_creates_blobs_tree_and_commit(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch,
            json_response({"object": {"sha": "basesha"}}),
            json_response({"tree": {"sha": "treesha"}}),
            json_response({"sha": "blob1"}),
            json_response({"sha": "blob2"}),
            json_response({"sha": "treesha2"}),
            json_response({"sha": "commitsha"}),
            json_response({}),
        )
        client = make_client()
        files = [
            {"path": "a.py", "content": "print(1)"},
            {"path": "b.py", "content": "print(2)"},
        ]

        result = client.push_files("o", "r", "feature", files, "msg")

        assert result == {
            "commit": {"sha": "commitsha"},
            "files": 2,
            "tree": "treesha2",
        }
        methods = [req.get_method() for req in captured]
        assert methods == ["GET", "GET", "POST", "POST", "POST", "POST", "PATCH"]
        blob_payload = json.loads(captured[2].data.decode("utf-8"))
        assert blob_payload == {"content": "print(1)", "encoding": "utf-8"}
        tree_payload = json.loads(captured[4].data.decode("utf-8"))
        assert tree_payload["base_tree"] == "treesha"
        assert tree_payload["tree"][0]["sha"] == "blob1"
        commit_payload = json.loads(captured[5].data.decode("utf-8"))
        assert commit_payload == {
            "message": "msg",
            "tree": "treesha2",
            "parents": ["basesha"],
        }
        assert json.loads(captured[6].data.decode("utf-8")) == {"sha": "commitsha"}


class TestGitHubBottlesAndPrs:
    """Fleet bottles, pull requests and comments."""

    def test_add_comment_posts_body(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"id": 1}))
        client = make_client()

        client.add_comment("o", "r", 5, "a comment")

        assert captured[0].full_url == (
            "https://api.github.com/repos/o/r/issues/5/comments"
        )
        assert json.loads(captured[0].data.decode("utf-8")) == {"body": "a comment"}

    def test_merge_pull_request_sends_merge_method(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"merged": True}))
        client = make_client()

        client.merge_pull_request("o", "r", 5)

        req = captured[0]
        assert req.get_method() == "PUT"
        assert req.full_url == "https://api.github.com/repos/o/r/pulls/5/merge"
        assert json.loads(req.data.decode("utf-8")) == {"merge_method": "merge"}

    def test_merge_pull_request_includes_commit_title(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"merged": True}))
        client = make_client()

        client.merge_pull_request("o", "r", 5, commit_title="Ship it", merge_method="squash")

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload == {"merge_method": "squash", "commit_title": "Ship it"}

    def test_get_bottles_reads_markdown_files(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            json_response([
                {"type": "file", "name": "one.md", "path": "message-in-a-bottle/one.md", "sha": "s1"},
                {"type": "file", "name": "notes.txt", "path": "message-in-a-bottle/notes.txt"},
                {"type": "dir", "name": "sub", "path": "message-in-a-bottle/sub"},
            ]),
            json_response({"encoding": "utf-8", "content": "bottle body"}),
        )
        client = make_client()

        bottles = client.get_bottles("acme", "fleet-msgs")

        assert bottles == [{
            "title": "one",
            "content": "bottle body",
            "path": "message-in-a-bottle/one.md",
            "sha": "s1",
        }]

    def test_get_bottles_empty_when_directory_missing(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(404, "no dir"))
        client = make_client()

        assert client.get_bottles("acme", "fleet-msgs") == []

    def test_push_bottle_writes_to_the_bottle_directory(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"content": {"sha": "s"}}))
        client = make_client()

        result = client.push_bottle("acme", "fleet-msgs", "hello", title="greeting")

        assert result["status"] == "created"
        assert result["bottle"]["path"] == "message-in-a-bottle/greeting.md"
        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["branch"] == "main"
        assert payload["message"] == "Add bottle: greeting"
        assert base64.b64decode(payload["content"]).decode("utf-8") == "hello"

    def test_push_bottle_generates_a_title_when_missing(self, monkeypatch):
        install_urlopen(monkeypatch, json_response({}))
        client = make_client()

        result = client.push_bottle("acme", "fleet-msgs", "hello")

        assert result["bottle"]["path"].startswith("message-in-a-bottle/bottle-")

    def test_check_rate_limit_returns_the_api_response(self, monkeypatch):
        captured = install_urlopen(monkeypatch, json_response({"resources": {}}))
        client = make_client()

        assert client.check_rate_limit() == {"resources": {}}
        assert captured[0].full_url == "https://api.github.com/rate_limit"


class TestGitHubClone:
    """Local clone through subprocess."""

    def test_clone_runs_git_clone(self, monkeypatch, tmp_path):
        calls: list = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = make_client()
        target = tmp_path / "clone"

        result = client.clone("https://github.com/o/r.git", target, branch="main")

        assert result == target
        assert calls[0][:2] == ["git", "clone"]
        assert "--branch" in calls[0]
        assert "main" in calls[0]

    def test_clone_without_branch_omits_branch_flags(self, monkeypatch, tmp_path):
        calls: list = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = make_client()

        client.clone("https://github.com/o/r.git", tmp_path / "clone")

        assert "--branch" not in calls[0]

    def test_clone_failure_raises_github_error(self, monkeypatch, tmp_path):
        def fake_run(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="fatal: not found")

        monkeypatch.setattr(subprocess, "run", fake_run)
        client = make_client()

        with pytest.raises(GitHubError) as excinfo:
            client.clone("https://github.com/o/r.git", tmp_path / "clone")

        assert "Clone failed" in str(excinfo.value)
