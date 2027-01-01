"""HTTP-layer tests for the Ollama provider.

The provider talks to a local Ollama server over urllib, so the tests drive
urllib.request.urlopen directly -- no server, no network, no sleeping.
"""

from __future__ import annotations

import asyncio
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.llm.base import LLMError, LLMUnavailableError
from git_agent.llm.ollama import OllamaProvider


class FakeResponse:
    """Minimal stand-in for an http.client.HTTPResponse."""

    def __init__(self, body: bytes = b"", lines: list[bytes] | None = None) -> None:
        self._body = body
        self._lines = lines or []
        self.headers: dict[str, str] = {}

    def read(self) -> bytes:
        return self._body

    def __iter__(self):
        return iter(self._lines)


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
    return captured


def ok_body(content: str = "hello") -> bytes:
    return json.dumps({
        "message": {"role": "assistant", "content": content},
        "prompt_eval_count": 6,
        "eval_count": 2,
    }).encode("utf-8")


MESSAGES = [{"role": "user", "content": "hi"}]


class TestOllamaRequest:
    """The request that is sent to the Ollama server."""

    def test_complete_posts_chat_payload(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body("answer")))
        provider = OllamaProvider(model="llama3", base_url="http://localhost:11434")

        text = provider.complete(MESSAGES)

        assert text == "answer"
        req = captured[0]
        assert req.full_url == "http://localhost:11434/api/chat"
        assert req.get_method() == "POST"
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["model"] == "llama3"
        assert payload["messages"] == MESSAGES
        assert payload["stream"] is False
        assert payload["options"]["temperature"] == 0.7
        assert payload["options"]["num_predict"] == 4096

    def test_extra_options_are_forwarded(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OllamaProvider(model="llama3", keep_alive="5m", num_ctx=8192)

        provider.complete(MESSAGES)

        options = json.loads(captured[0].data.decode("utf-8"))["options"]
        assert options["keep_alive"] == "5m"
        assert options["num_ctx"] == 8192

    def test_base_url_trailing_slash_is_stripped(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OllamaProvider(base_url="http://localhost:11434/")

        provider.complete(MESSAGES)

        assert captured[0].full_url == "http://localhost:11434/api/chat"

    def test_usage_is_recorded(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OllamaProvider()

        provider.complete(MESSAGES)

        usage = provider.get_last_usage()
        assert usage is not None
        assert usage.prompt_tokens == 6
        assert usage.completion_tokens == 2
        assert usage.total_tokens == 8


class TestOllamaModelManagement:
    """Model listing, pulling and inspection."""

    def test_list_models_returns_models(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(json.dumps({
            "models": [{"name": "llama3"}, {"name": "codellama"}],
        }).encode("utf-8")))
        provider = OllamaProvider()

        models = provider.list_models()

        assert [m["name"] for m in models] == ["llama3", "codellama"]
        assert captured[0].full_url == "http://localhost:11434/api/tags"
        assert captured[0].get_method() == "GET"

    def test_list_models_failure_raises_unavailable(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("no server"))
        provider = OllamaProvider()

        with pytest.raises(LLMUnavailableError) as excinfo:
            provider.list_models()

        assert "Failed to list models" in str(excinfo.value)

    def test_pull_model_posts_name(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(
            json.dumps({"status": "success"}).encode("utf-8")
        ))
        provider = OllamaProvider()

        result = provider.pull_model("llama3")

        assert result == {"status": "success"}
        req = captured[0]
        assert req.full_url == "http://localhost:11434/api/pull"
        assert req.get_method() == "POST"
        assert json.loads(req.data.decode("utf-8")) == {"name": "llama3", "stream": False}

    def test_pull_model_failure_raises_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("no server"))
        provider = OllamaProvider()

        with pytest.raises(LLMError) as excinfo:
            provider.pull_model("llama3")

        assert "Failed to pull model 'llama3'" in str(excinfo.value)

    def test_show_model_info_posts_name(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(
            json.dumps({"details": {"family": "llama"}}).encode("utf-8")
        ))
        provider = OllamaProvider(model="llama3")

        result = provider.show_model_info()

        assert result["details"]["family"] == "llama"
        req = captured[0]
        assert req.full_url == "http://localhost:11434/api/show"
        assert json.loads(req.data.decode("utf-8")) == {"name": "llama3"}

    def test_show_model_info_failure_raises_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("no server"))
        provider = OllamaProvider()

        with pytest.raises(LLMError) as excinfo:
            provider.show_model_info()

        assert "Failed to show model info" in str(excinfo.value)


class TestOllamaErrorsAndStreaming:
    """Transport failures, async completion and streaming."""

    def test_url_error_raises_unavailable(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("connection refused"))
        provider = OllamaProvider()

        with pytest.raises(LLMUnavailableError) as excinfo:
            provider.complete(MESSAGES)

        assert "Cannot connect to Ollama at http://localhost:11434" in str(excinfo.value)

    def test_unexpected_error_raises_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, ValueError("odd"))
        provider = OllamaProvider()

        with pytest.raises(LLMError) as excinfo:
            provider.complete(MESSAGES)

        assert "Ollama request failed" in str(excinfo.value)

    def test_acomplete_returns_text(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(ok_body("async answer")))
        provider = OllamaProvider()

        assert asyncio.run(provider.acomplete(MESSAGES)) == "async answer"

    def test_stream_yields_content(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b'{"message": {"content": "Hel"}}',
            b'{"message": {"content": "lo"}}',
        ]))
        provider = OllamaProvider()

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["Hel", "lo"]

    def test_stream_stops_at_done(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b'{"message": {"content": "one"}, "done": false}',
            b'{"message": {"content": "two"}, "done": true}',
            b'{"message": {"content": "never"}, "done": false}',
        ]))
        provider = OllamaProvider()

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["one", "two"]

    def test_stream_ignores_blank_and_malformed_lines(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b"   ",
            b"not-json",
            b'{"message": {"content": "ok"}}',
        ]))
        provider = OllamaProvider()

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["ok"]

    def test_stream_transport_failure_raises_unavailable(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("down"))
        provider = OllamaProvider()

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        with pytest.raises(LLMUnavailableError) as excinfo:
            asyncio.run(collect())

        assert "Streaming error" in str(excinfo.value)

    def test_invalid_messages_rejected_before_request(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OllamaProvider()

        with pytest.raises(ValueError):
            provider.complete([{"role": "bogus", "content": "x"}])

        assert captured == []
