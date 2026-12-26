"""HTTP-layer tests for the OpenAI-compatible provider.

Drives the provider at its transport seam (urllib.request.urlopen) so the
request sent, the response parsed and the error raised are all asserted --
no network, no sleeping.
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

from git_agent.llm.base import (
    LLMAuthError,
    LLMError,
    LLMRateLimitError,
    LLMUnavailableError,
)
from git_agent.llm.openai_compat import OpenAICompatibleProvider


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
    return urllib.error.HTTPError(
        url="https://api.openai.com/v1/chat/completions",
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


def header(req: urllib.request.Request, name: str) -> str | None:
    """Case-insensitive lookup of a request header."""
    lowered = {k.lower(): v for k, v in req.headers.items()}
    return lowered.get(name.lower())


def ok_body(content: str = "hello") -> bytes:
    return json.dumps({
        "choices": [{"message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 9, "completion_tokens": 4, "total_tokens": 13},
    }).encode("utf-8")


MESSAGES = [{"role": "user", "content": "hi"}]


class TestOpenAIRequest:
    """The request that is sent to an OpenAI-compatible endpoint."""

    def test_complete_posts_payload(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body("answer")))
        provider = OpenAICompatibleProvider(model="gpt-4o-mini", api_key="k")

        text = provider.complete(MESSAGES)

        assert text == "answer"
        req = captured[0]
        assert req.full_url == "https://api.openai.com/v1/chat/completions"
        assert req.get_method() == "POST"
        payload = json.loads(req.data.decode("utf-8"))
        assert payload["model"] == "gpt-4o-mini"
        assert payload["messages"] == MESSAGES
        assert payload["temperature"] == 0.7
        assert payload["max_tokens"] == 4096
        assert payload["top_p"] == 1.0

    def test_authorization_header(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="secret-key")

        provider.complete(MESSAGES)

        assert header(captured[0], "authorization") == "Bearer secret-key"

    def test_no_authorization_header_without_api_key(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="")

        provider.complete(MESSAGES)

        assert header(captured[0], "authorization") is None

    def test_custom_headers_from_kwargs(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="k", headers={"X-Org": "acme"})

        provider.complete(MESSAGES)

        assert header(captured[0], "x-org") == "acme"

    def test_custom_api_base(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="k", api_base="https://llm.internal/v1/")

        provider.complete(MESSAGES)

        assert captured[0].full_url == "https://llm.internal/v1/chat/completions"

    def test_optional_payload_keys_are_forwarded(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="k")

        provider.complete(MESSAGES, response_format={"type": "json_object"}, seed=7)

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["response_format"] == {"type": "json_object"}
        assert payload["seed"] == 7

    def test_usage_is_recorded(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="k")

        provider.complete(MESSAGES)

        usage = provider.get_last_usage()
        assert usage is not None
        assert usage.prompt_tokens == 9
        assert usage.completion_tokens == 4
        assert usage.total_tokens == 13

    def test_invalid_messages_rejected_before_request(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(ok_body()))
        provider = OpenAICompatibleProvider(api_key="k")

        with pytest.raises(ValueError):
            provider.complete([])

        assert captured == []


class TestOpenAIErrors:
    """The error raised for each HTTP failure mode."""

    def test_401_raises_auth_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(401, "no key"))
        provider = OpenAICompatibleProvider(api_key="k")

        with pytest.raises(LLMAuthError) as excinfo:
            provider.complete(MESSAGES)

        assert "Authentication failed (HTTP 401)" in str(excinfo.value)

    def test_403_raises_auth_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(403, "denied"))
        provider = OpenAICompatibleProvider(api_key="k")

        with pytest.raises(LLMAuthError):
            provider.complete(MESSAGES)

    def test_429_retries_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch, http_error(429, "slow"), FakeResponse(ok_body("recovered"))
        )
        provider = OpenAICompatibleProvider(api_key="k")

        assert provider.complete(MESSAGES) == "recovered"
        assert len(captured) == 2

    def test_429_exhausted_raises_rate_limit_error(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            http_error(429, "slow"),
            http_error(429, "slow"),
            http_error(429, "slow"),
            http_error(429, "slow"),
        )
        provider = OpenAICompatibleProvider(api_key="k", max_retries=3)

        with pytest.raises(LLMRateLimitError) as excinfo:
            provider.complete(MESSAGES)

        assert "Rate limited after 3 retries" in str(excinfo.value)

    def test_500_retries_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch, http_error(503, "unavailable"), FakeResponse(ok_body("ok"))
        )
        provider = OpenAICompatibleProvider(api_key="k")

        assert provider.complete(MESSAGES) == "ok"
        assert len(captured) == 2

    def test_500_exhausted_raises_unavailable(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            http_error(500, "boom"),
            http_error(500, "boom"),
            http_error(500, "boom"),
            http_error(500, "boom"),
        )
        provider = OpenAICompatibleProvider(api_key="k", max_retries=3)

        with pytest.raises(LLMUnavailableError) as excinfo:
            provider.complete(MESSAGES)

        assert "Server error HTTP 500" in str(excinfo.value)

    def test_other_4xx_raises_generic_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, http_error(400, "bad request"))
        provider = OpenAICompatibleProvider(api_key="k")

        with pytest.raises(LLMError) as excinfo:
            provider.complete(MESSAGES)

        assert "HTTP error 400" in str(excinfo.value)

    def test_url_error_retries_then_succeeds(self, monkeypatch):
        captured = install_urlopen(
            monkeypatch,
            urllib.error.URLError("refused"),
            FakeResponse(ok_body("back")),
        )
        provider = OpenAICompatibleProvider(api_key="k")

        assert provider.complete(MESSAGES) == "back"
        assert len(captured) == 2

    def test_url_error_exhausted_raises_unavailable(self, monkeypatch):
        install_urlopen(
            monkeypatch,
            urllib.error.URLError("refused"),
            urllib.error.URLError("refused"),
            urllib.error.URLError("refused"),
            urllib.error.URLError("refused"),
        )
        provider = OpenAICompatibleProvider(api_key="k", max_retries=3)

        with pytest.raises(LLMUnavailableError) as excinfo:
            provider.complete(MESSAGES)

        assert "Connection failed" in str(excinfo.value)

    def test_unexpected_error_raises_generic_llm_error(self, monkeypatch):
        install_urlopen(monkeypatch, ValueError("odd"))
        provider = OpenAICompatibleProvider(api_key="k")

        with pytest.raises(LLMError) as excinfo:
            provider.complete(MESSAGES)

        assert "Unexpected error" in str(excinfo.value)


class TestOpenAIAsyncToolsAndStreaming:
    """Async completion, tool calling and streaming."""

    def test_acomplete_returns_text(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(ok_body("async answer")))
        provider = OpenAICompatibleProvider(api_key="k")

        assert asyncio.run(provider.acomplete(MESSAGES)) == "async answer"

    def test_complete_with_tools_returns_text_and_tool_calls(self, monkeypatch):
        captured = install_urlopen(monkeypatch, FakeResponse(json.dumps({
            "choices": [{
                "message": {
                    "content": "calling a tool",
                    "tool_calls": [{
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }],
                },
            }],
        }).encode("utf-8")))
        provider = OpenAICompatibleProvider(api_key="k")
        tools = [{
            "type": "function",
            "function": {"name": "read_file", "parameters": {"type": "object"}},
        }]

        text, calls = provider._complete_sync_with_tools(
            MESSAGES, tools, temperature=0.7, max_tokens=512,
        )

        assert text == "calling a tool"
        assert calls[0]["function"]["name"] == "read_file"

        payload = json.loads(captured[0].data.decode("utf-8"))
        assert payload["tools"] == tools
        assert payload["max_tokens"] == 512

    def test_stream_yields_content(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b'data: {"choices": [{"delta": {"content": "Hel"}}]}',
            b'data: {"choices": [{"delta": {"content": "lo"}}]}',
            b"data: [DONE]",
        ]))
        provider = OpenAICompatibleProvider(api_key="k")

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["Hel", "lo"]

    def test_stream_ignores_malformed_lines(self, monkeypatch):
        install_urlopen(monkeypatch, FakeResponse(lines=[
            b"data: not-json",
            b'data: {"choices": [{"delta": {"content": "ok"}}]}',
        ]))
        provider = OpenAICompatibleProvider(api_key="k")

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        assert asyncio.run(collect()) == ["ok"]

    def test_stream_transport_failure_raises_unavailable(self, monkeypatch):
        install_urlopen(monkeypatch, urllib.error.URLError("down"))
        provider = OpenAICompatibleProvider(api_key="k")

        async def collect():
            return [chunk async for chunk in provider.stream(MESSAGES)]

        with pytest.raises(LLMUnavailableError) as excinfo:
            asyncio.run(collect())

        assert "Streaming error" in str(excinfo.value)

    def test_malformed_response_raises_llm_error(self):
        with pytest.raises(LLMError) as excinfo:
            OpenAICompatibleProvider._extract_text({"no_choices": []})

        assert "Malformed response" in str(excinfo.value)

    def test_malformed_tool_response_raises_llm_error(self):
        with pytest.raises(LLMError):
            OpenAICompatibleProvider._extract_text_and_tools({"no_choices": []})
