"""
Behavioral tests for the rate-limited GitHub API client (git_agent.github.client).

The HTTP layer is exercised through a fake urlopen, so the tests are
deterministic, offline and instant: retries, error mapping, caching and
pagination are all covered without touching the network.
"""

from __future__ import annotations

import base64
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.github.client import (
    GitHubAPIClient,
    GitHubError,
    GitHubNotFoundError,
    GitHubRateLimitError,
)


class FakeResponse:
    """Minimal stand-in for the object urlopen returns."""

    def __init__(self, body="", headers=None, status=200):
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}
        self.status = status

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeHTTPError(urllib.error.HTTPError):
    """HTTPError with a readable body, as GitHub returns it."""

    def __init__(self, code, body="", headers=None):
        super().__init__(url="https://api.github.test/x", code=code, msg="err",
                         hdrs=None, fp=None)
        self._body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = headers or {}

    def read(self):
        return self._body


@pytest.fixture()
def no_sleep(monkeypatch):
    """Retries must not actually sleep."""
    monkeypatch.setattr("git_agent.github.client.time.sleep", lambda _seconds: None)


@pytest.fixture()
def client():
    return GitHubAPIClient(token="tok", api_base="https://api.github.test")


def install(monkeypatch, responses):
    """Make urlopen return *responses* in order; the last one repeats."""
    calls = []
    queue = list(responses)

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr("git_agent.github.client.urllib.request.urlopen", fake_urlopen)
    return calls


# -- request plumbing --------------------------------------------------------

def test_get_returns_the_parsed_body(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse(json.dumps({"ok": True}))])
    assert client._request("GET", "/repos/o/r") == {"ok": True}
    assert calls[0].full_url == "https://api.github.test/repos/o/r"
    assert calls[0].get_header("Authorization") == "Bearer tok"
    assert calls[0].get_method() == "GET"


def test_empty_body_is_an_empty_dict(client, monkeypatch):
    install(monkeypatch, [FakeResponse("")])
    assert client._request("GET", "/repos/o/r") == {}


def test_query_parameters_are_appended(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse("{}")])
    client._request("GET", "/repos/o/r", params={"a": 1, "b": None})
    assert calls[0].full_url == "https://api.github.test/repos/o/r?a=1"


def test_extra_headers_override_the_defaults(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse("{}")])
    client._request("GET", "/x", headers={"Accept": "text/plain"})
    assert calls[0].get_header("Accept") == "text/plain"


def test_json_body_is_sent_with_a_content_type(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse("{}")])
    client._request("POST", "/x", data={"a": 1})
    assert calls[0].data == json.dumps({"a": 1}).encode("utf-8")
    assert calls[0].get_header("Content-type") == "application/json"


# -- error mapping -----------------------------------------------------------

def test_404_raises_not_found(client, monkeypatch):
    install(monkeypatch, [FakeHTTPError(404, '{"message": "Not Found"}')])
    with pytest.raises(GitHubNotFoundError):
        client._request("GET", "/repos/o/r")


def test_403_rate_limit_raises_rate_limit_error(client, monkeypatch):
    install(monkeypatch, [FakeHTTPError(403, "API rate limit exceeded")])
    with pytest.raises(GitHubRateLimitError):
        client._request("GET", "/repos/o/r")


def test_other_http_errors_raise_github_error(client, monkeypatch):
    install(monkeypatch, [FakeHTTPError(422, "Validation Failed")])
    with pytest.raises(GitHubError) as exc:
        client._request("GET", "/repos/o/r")
    assert "HTTP 422" in str(exc.value)


def test_server_errors_are_retried(client, monkeypatch, no_sleep):
    calls = install(monkeypatch, [
        FakeHTTPError(500, "boom"),
        FakeResponse(json.dumps({"ok": True})),
    ])
    assert client._request("GET", "/repos/o/r") == {"ok": True}
    assert len(calls) == 2


def test_retries_are_bounded(client, monkeypatch, no_sleep):
    calls = install(monkeypatch, [FakeHTTPError(500, "boom")])
    with pytest.raises(GitHubError):
        client._request("GET", "/repos/o/r")
    assert len(calls) == client.max_retries


def test_url_errors_become_github_errors(client, monkeypatch, no_sleep):
    install(monkeypatch, [urllib.error.URLError("no route")])
    with pytest.raises(GitHubError) as exc:
        client._request("GET", "/repos/o/r")
    assert "URL error" in str(exc.value)


def test_unexpected_errors_become_github_errors(client, monkeypatch, no_sleep):
    install(monkeypatch, [RuntimeError("kaboom")])
    with pytest.raises(GitHubError) as exc:
        client._request("GET", "/repos/o/r")
    assert "Request failed" in str(exc.value)


# -- rate limit bookkeeping --------------------------------------------------

def test_rate_limit_headers_are_recorded(client, monkeypatch):
    headers = {
        "X-RateLimit-Limit": "5000",
        "X-RateLimit-Remaining": "4999",
        "X-RateLimit-Reset": "1700000000",
        "X-RateLimit-Used": "1",
    }
    install(monkeypatch, [FakeResponse("{}", headers=headers)])
    client._request("GET", "/repos/o/r")
    assert client._rate_limit.limit == 5000
    assert client._rate_limit.remaining == 4999
    assert client._rate_limit.reset == 1700000000
    assert client._rate_limit.used == 1


# -- caching -----------------------------------------------------------------

def test_org_repos_are_cached(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse(json.dumps([{"full_name": "o/r"}]))])
    first = client.list_org_repos("org")
    second = client.list_org_repos("org")
    assert first == second == [{"full_name": "o/r"}]
    assert len(calls) == 1


def test_invalidating_the_cache_forces_a_refetch(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse(json.dumps([{"full_name": "o/r"}]))])
    client.list_org_repos("org")
    assert client.invalidate_cache("org_repos") == 1
    client.list_org_repos("org")
    assert len(calls) == 2


def test_invalidating_everything_clears_the_cache(client, monkeypatch):
    install(monkeypatch, [FakeResponse(json.dumps([]))])
    client.list_org_repos("org")
    assert client.invalidate_cache() == 1
    assert client._cache == {}


# -- pagination --------------------------------------------------------------

def test_pagination_collects_every_page(client, monkeypatch):
    page_one = json.dumps([{"n": i} for i in range(100)])
    page_two = json.dumps([{"n": 100}])
    calls = install(monkeypatch, [FakeResponse(page_one), FakeResponse(page_two)])
    items = client._paginated_request("/orgs/o/repos", per_page=100)
    assert len(items) == 101
    assert len(calls) == 2


def test_pagination_unwraps_a_dict_payload(client, monkeypatch):
    install(monkeypatch, [FakeResponse(json.dumps({"items": [{"n": 1}]}))])
    assert client._paginated_request("/search") == [{"n": 1}]


# -- file helpers ------------------------------------------------------------

def test_file_contents_are_base64_decoded(client, monkeypatch):
    encoded = base64.b64encode(b"hello file").decode("utf-8")
    install(monkeypatch, [FakeResponse(json.dumps({"encoding": "base64", "content": encoded}))])
    assert client.get_file_contents("o", "r", "a.txt") == "hello file"


def test_missing_file_reads_as_none(client, monkeypatch):
    install(monkeypatch, [FakeHTTPError(404, "Not Found")])
    assert client.get_file_contents("o", "r", "missing.txt") is None


def test_writing_a_file_base64_encodes_the_content(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse("{}")])
    client.create_or_update_file("o", "r", "a.txt", "hello", "msg", "main")
    body = json.loads(calls[0].data.decode("utf-8"))
    assert base64.b64decode(body["content"]).decode("utf-8") == "hello"
    assert body["branch"] == "main"
    assert body["message"] == "msg"


def test_writing_a_file_passes_the_sha_when_updating(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse("{}")])
    client.create_or_update_file("o", "r", "a.txt", "hello", "msg", "main", sha="abc123")
    assert json.loads(calls[0].data.decode("utf-8"))["sha"] == "abc123"


# -- repository and branch helpers ------------------------------------------

def test_create_branch_resolves_the_source_sha_first(client, monkeypatch):
    calls = install(monkeypatch, [
        FakeResponse(json.dumps({"object": {"sha": "deadbeef"}})),
        FakeResponse("{}"),
    ])
    client.create_branch("o", "r", "feature", from_branch="main")
    assert calls[0].full_url.endswith("/git/ref/heads/main")
    body = json.loads(calls[1].data.decode("utf-8"))
    assert body == {"ref": "refs/heads/feature", "sha": "deadbeef"}


def test_forking_drops_the_cached_org_repos(client, monkeypatch):
    install(monkeypatch, [FakeResponse(json.dumps([]))])
    client.list_org_repos("org")
    client.fork_repo("o", "r")
    assert "org_repos:org" not in client._cache


def test_pull_requests_are_posted_with_title_and_base(client, monkeypatch):
    calls = install(monkeypatch, [FakeResponse("{}")])
    client.create_pull_request("o", "r", "Title", "Body", "feature", base="main")
    body = json.loads(calls[0].data.decode("utf-8"))
    assert body["title"] == "Title"
    assert body["head"] == "feature"
    assert body["base"] == "main"
