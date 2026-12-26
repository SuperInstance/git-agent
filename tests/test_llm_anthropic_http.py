"""HTTP-layer tests for the Anthropic provider.

These drive the provider at its real transport seam (urllib.request.urlopen) so
the request that would be sent, the response that is parsed and the error that
is raised are all asserted -- with no network and no sleeping.
"""

from __future__ import annotations

import asyncio
import io
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.llm.anthropic import AnthropicProvider
from git_agent.llm.base import (
    LLMAuthError,
    LLMError,
    LLMRateLimitError,
    LLMUnavailableError,
)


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


def http_error(code: int, body: str = "boom") -> urllib.error.HTTPError:
    """Build a real urllib HTTPError so the provider's own handler runs."""
    return urllib.error.HTTPError(
        url="https://api.anthropic.com/v1/messages",
        code=code,
        msg="error",
        hdrs={},
        fp=io.BytesIO(body.encode("utf-8")),
    )


def install_urlopen(monkeypatch: pytest.MonkeyPatch, *results: Any) -> list:
    """Patch urllib.request.urlopen with a scripted sequence of results.

    Each result is either an exception to raise or a response to return.
    Returns the list of captured requests.
    """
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


def ok_body(content: str = "hello", input_tokens: int = 7, output_tokens: int = 3) -> bytes:
    return json.dumps({
        "content": [{"type": "text", "text": content}],
        "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
    }).encode("utf-8")


def header(req: urllib.request.Request, name: str) -> str | None:
    """Case-insensitive lookup of a request header."""
    lowered = {k.lower(): v for k, v in req.headers.items()}
    return lowered.get(name.lower())


MESSAGES = [{"role": "user", "content": "hi"}]


class TestAnthropicRequest:
    """The request that is sent to the Anthropic Messages API."""

    def test_complete_posts_converted_payload(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body("answer")))
        provider = AnthropicProvider(model="claude-sonnet-4-20250514", api_key="k")

        text = provider.complete(MESSAGES)

        assert text == "answer"
        assert len(captured) == 1
        req = captured[0]
        assert req.full_url == "https://api.anthropic.com/v1/messages"
        assert req.get_method() == "POST"
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["model"] == "claude-sonnet-4-20250514"
        assert payload["messages"] == [{"role": "user", "content": "hi"}]
        assert payload["max_tokens"] == 4096
        assert payload["temperature"] == 0.7

    def test_system_prompt_is_sent_as_top_level_field(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = AnthropicProvider(api_key="k")

        provider.complete([
            {"role": "system", "content": "be terse"},
            {"role": "user", "content": "hi"},
        ])

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["system"] == "be terse"
        # Anthropic does not allow a "system" role inside the messages array.
        assert all(m["role"] != "system" for m in payload["messages"])

    def test_request_headers(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = AnthropicProvider(api_key="secret-key", anthropic_version="2024-01-01")

        provider.complete(MESSAGES)

        req = captured[0]
        assert header(req, "x-api-key") == "secret-key"
        assert header(req, "anthropic-version") == "2024-01-01"
        assert header(req, "content-type") == "application/json"

    def test_custom_headers_from_kwargs(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = AnthropicProvider(api_key="k", headers={"X-Trace": "abc"})

        provider.complete(MESSAGES)

        assert header(captured[0], "x-trace") == "abc"

    def test_api_base_is_configurable(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = AnthropicProvider(api_key="k", api_base="https://proxy.example.com/")

        provider.complete(MESSAGES)

        assert captured[0].full_url == "https://proxy.example.com/v1/messages"

    def test_optional_payload_keys_are_forwarded(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = AnthropicProvider(api_key="k")

        provider.complete(MESSAGES, top_p=0.5, stop_sequences=["END"])

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["top_p"] == 0.5
        assert payload["stop_sequences"] == ["END"]

    def test_usage_is_recorded(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(ok_body(input_tokens=11, output_tokens=5)))
        provider = AnthropicProvider(api_key="k")

        provider.complete(MESSAGES)

        usage = provider.get_last_usage()
        assert usage is not None
        assert usage.prompt_tokens == 11
        assert usage.completion_tokens == 5
        assert usage.total_tokens == 16


class TestAnthropicErrors:
    """The error that is raised for each HTTP failure mode."""

    def test_401_raises_auth_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(401, "bad key"))
        provider = AnthropicProvider(api_key="k")

        with pytest.raises(LLMAuthError) as excinfo:
            provider.complete(MESSAGES)

        assert "Authentication failed (HTTP 401)" in str(excinfo.value)
        assert "bad key" in str(excinfo.value)

    def test_403_raises_auth_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(403, "forbidden"))
        provider = AnthropicProvider(api_key="k")

        with pytest.raises(LLMAuthError):
            provider.complete(MESSAGES)

    def test_429_retries_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch, http_error(429, "slow down"), FakeResponse(ok_body("recovered"))
        )
        provider = AnthropicProvider(api_key="k")

        assert provider.complete(MESSAGES) == "recovered"
        assert len(captured) == 2

    def test_429_exhausted_raises_rate_limit_error(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            http_error(429, "slow down"),
            http_error(429, "slow down"),
            http_error(429, "slow down"),
            http_error(429, "slow down"),
        )
        provider = AnthropicProvider(api_key="k", max_retries=3)

        with pytest.raises(LLMRateLimitError) as excinfo:
            provider.complete(MESSAGES)

        assert "Rate limited after 3 retries" in str(excinfo.value)

    def test_500_retries_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch, http_error(500, "server"), FakeResponse(ok_body("ok"))
        )
        provider = AnthropicProvider(api_key="k")

        assert provider.complete(MESSAGES) == "ok"
        assert len(captured) == 2

    def test_500_exhausted_raises_unavailable(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            http_error(500, "server"),
            http_error(500, "server"),
            http_error(500, "server"),
            http_error(500, "server"),
        )
        provider = AnthropicProvider(api_key="k", max_retries=3)

        with pytest.raises(LLMUnavailableError) as excinfo:
            provider.complete(MESSAGES)

        assert "Server error HTTP 500" in str(excinfo.value)

    def test_other_4xx_raises_generic_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(418, "teapot"))
        provider = AnthropicProvider(api_key="k")

        with pytest.raises(LLMError) as excinfo:
            provider.complete(MESSAGES)

        assert "HTTP error 418" in str(excinfo.value)

    def test_url_error_retries_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch,
            urllib.error.URLError("connection refused"),
            FakeResponse(ok_body("back")),
        )
        provider = AnthropicProvider(api_key="k")

        assert provider.complete(MESSAGES) == "back"
        assert len(captured) == 2

    def test_url_error_exhausted_raises_unavailable(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            urllib.error.URLError("connection refused"),
            urllib.error.URLError("connection refused"),
            urllib.error.URLError("connection refused"),
            urllib.error.URLError("connection refused"),
        )
        provider = AnthropicProvider(api_key="k", max_retries=3)

        with pytest.raises(LLMUnavailableError) as excinfo:
            provider.complete(MESSAGES)

        assert "Connection failed" in str(excinfo.value)

    def test_unexpected_error_raises_generic_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, ValueError("something odd"))
        provider = AnthropicProvider(api_key="k")

        with pytest.raises(LLMError) as excinfo:
            provider.complete(MESSAGES)

        assert "Unexpected error" in str(excinfo.value)

    def test_invalid_messages_rejected_before_request(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = AnthropicProvider(api_key="k")

        with pytest.raises(ValueError):
            provider.complete([{"role": "user"}])

        assert captured == []


class TestAnthropicAsyncAndTools:
    """Async completion, tool calling and streaming."""

    def test_acomplete_returns_text(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(ok_body("async answer")))
        provider = AnthropicProvider(api_key="k")

        result = asyncio.run(provider.acomplete(MESSAGES))

        assert result == "async answer"

    def test_complete_with_tools_returns_text_and_tool_calls(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(json.dumps({
            "content": [
                {"type": "text", "text": "calling a tool"},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "read_file",
                    "input": {"path": "a.py"},
                },
            ],
        }).encode("utf-8")))
        provider = AnthropicProvider(api_key="k")
        tools = [{
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "read a file",
                "parameters": {"type": "object", "properties": {}},
            },
        }]

        text, calls = provider._complete_sync_with_tools(
            MESSAGES, tools, temperature=0.7, max_tokens=1024,
        )

        assert text == "calling a tool"
        assert len(calls) == 1
        assert calls[0]["id"] == "toolu_1"
        assert calls[0]["function"]["name"] == "read_file"
        assert json.loads(calls[0]["function"]["arguments"]) == {"path": "a.py"}

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["tools"] == [{
            "name": "read_file",
            "description": "read a file",
            "input_schema": {"type": "object", "properties": {}},
        }]

    def test_stream_yields_text_deltas(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b'data: {"type": "content_block_delta", "delta": {"text": "Hello"}}',
            b'data: {"type": "content_block_delta", "delta": {"text": " world"}}',
        ]))
        provider = AnthropicProvider(api_key="k")

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["Hello", " world"]

    def test_stream_ignores_non_data_and_malformed_lines(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b": keep-alive",
            b"event: ping",
            b"data: not-json",
            b'data: {"type": "content_block_delta", "delta": {"text": "ok"}}',
        ]))
        provider = AnthropicProvider(api_key="k")

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["ok"]

    def test_stream_transport_failure_raises_unavailable(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("down"))
        provider = AnthropicProvider(api_key="k")

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        with pytest.raises(LLMUnavailableError) as excinfo:
            asyncio.run(collect())

        assert "Streaming error" in str(excinfo.value)

    def test_malformed_response_raises_llm_error(self):
        with pytest.raises(LLMError) as excinfo:
            AnthropicProvider._extract_text({"no_content": True})

        assert "Malformed response" in str(excinfo.value)

    def test_malformed_tool_response_raises_llm_error(self):
        with pytest.raises(LLMError):
            AnthropicProvider._extract_text_and_tools({"no_content": True})
