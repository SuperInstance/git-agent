"""
Behavioral tests for LLM provider payload building and response parsing.

These are pure functions -- message conversion, request payload assembly and
response extraction -- so they are tested directly, offline, with no network
and no clock.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.llm.anthropic import AnthropicProvider
from git_agent.llm.base import LLMError
from git_agent.llm.ollama import OllamaProvider
from git_agent.llm.openai_compat import OpenAICompatibleProvider

# -- Anthropic: message conversion ------------------------------------------

def test_anthropic_extracts_the_system_prompt():
    system, messages = AnthropicProvider._convert_messages([
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello"},
    ])
    assert system == "be brief"
    assert messages == [{"role": "user", "content": "hello"}]


def test_anthropic_joins_multiple_system_messages():
    system, _ = AnthropicProvider._convert_messages([
        {"role": "system", "content": "one"},
        {"role": "system", "content": "two"},
    ])
    assert system == "one\n\ntwo"


def test_anthropic_has_no_system_prompt_when_there_is_none():
    system, _ = AnthropicProvider._convert_messages([{"role": "user", "content": "hi"}])
    assert system is None


def test_anthropic_keeps_assistant_turns():
    _, messages = AnthropicProvider._convert_messages([
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ])
    assert messages == [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "hello"},
    ]


def test_anthropic_converts_tool_results():
    _, messages = AnthropicProvider._convert_messages([
        {"role": "tool", "content": "42", "tool_call_id": "call_1"},
    ])
    assert messages == [{
        "role": "user",
        "content": [{
            "type": "tool_result",
            "tool_use_id": "call_1",
            "content": "42",
        }],
    }]


def test_anthropic_treats_unknown_roles_as_user():
    _, messages = AnthropicProvider._convert_messages([
        {"role": "wizard", "content": "abracadabra"},
    ])
    assert messages == [{"role": "user", "content": "abracadabra"}]


# -- Anthropic: tool conversion ---------------------------------------------

def test_anthropic_converts_function_tools():
    tools = AnthropicProvider._convert_tools([{
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read a file",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }])
    assert tools == [{
        "name": "read_file",
        "description": "Read a file",
        "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }]


def test_anthropic_passes_non_function_tools_through():
    other = {"type": "computer", "name": "mouse"}
    assert AnthropicProvider._convert_tools([other]) == [other]


# -- Anthropic: payload ------------------------------------------------------

def test_anthropic_payload_has_the_required_fields():
    provider = AnthropicProvider(model="claude-x", api_key="k")
    payload = provider._build_payload([{"role": "user", "content": "hi"}], 0.2, 100)
    assert payload == {
        "model": "claude-x",
        "messages": [{"role": "user", "content": "hi"}],
        "max_tokens": 100,
        "temperature": 0.2,
    }


def test_anthropic_payload_carries_optional_fields():
    provider = AnthropicProvider(api_key="k")
    payload = provider._build_payload([], 0.5, 10, stream=True, top_p=0.9, system="rules")
    assert payload["stream"] is True
    assert payload["top_p"] == 0.9
    assert payload["system"] == "rules"


def test_anthropic_payload_ignores_unknown_options():
    provider = AnthropicProvider(api_key="k")
    payload = provider._build_payload([], 0.5, 10, nonsense=1)
    assert "nonsense" not in payload


# -- Anthropic: response parsing --------------------------------------------

def test_anthropic_extracts_text_blocks():
    response = {"content": [
        {"type": "text", "text": "hello"},
        {"type": "tool_use", "id": "t1", "name": "f", "input": {"a": 1}},
    ]}
    assert AnthropicProvider._extract_text(response) == "hello"


def test_anthropic_extracts_empty_text_when_there_are_no_text_blocks():
    assert AnthropicProvider._extract_text({"content": []}) == ""


def test_anthropic_extract_text_rejects_malformed_responses():
    with pytest.raises(LLMError):
        AnthropicProvider._extract_text({"nope": []})


def test_anthropic_extracts_text_and_tool_calls():
    response = {"content": [
        {"type": "text", "text": "working"},
        {"type": "tool_use", "id": "t1", "name": "read_file", "input": {"path": "a.py"}},
    ]}
    text, calls = AnthropicProvider._extract_text_and_tools(response)
    assert text == "working"
    assert calls == [{
        "id": "t1",
        "type": "function",
        "function": {"name": "read_file", "arguments": '{"path": "a.py"}'},
    }]


def test_anthropic_extract_text_and_tools_rejects_malformed_responses():
    with pytest.raises(LLMError):
        AnthropicProvider._extract_text_and_tools({})


# -- OpenAI-compatible: payload ---------------------------------------------

def test_openai_payload_has_the_required_fields():
    provider = OpenAICompatibleProvider(model="gpt-x", api_key="k")
    payload = provider._build_payload([{"role": "user", "content": "hi"}], 0.1, 50)
    assert payload == {
        "model": "gpt-x",
        "messages": [{"role": "user", "content": "hi"}],
        "temperature": 0.1,
        "max_tokens": 50,
        "top_p": 1.0,
    }


def test_openai_payload_carries_optional_fields():
    provider = OpenAICompatibleProvider(api_key="k")
    payload = provider._build_payload([], 0.5, 10, stream=True, response_format={"type": "json"})
    assert payload["stream"] is True
    assert payload["response_format"] == {"type": "json"}


def test_openai_request_carries_the_api_key_and_json_content_type():
    provider = OpenAICompatibleProvider(api_key="secret", api_base="https://example.test/v1/")
    req = provider._make_request({"model": "m", "messages": []})
    assert req.full_url == "https://example.test/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer secret"
    assert req.get_header("Content-type") == "application/json"


def test_openai_request_omits_authorization_without_a_key():
    provider = OpenAICompatibleProvider()
    req = provider._make_request({"model": "m", "messages": []})
    assert req.get_header("Authorization") is None


# -- OpenAI-compatible: response parsing ------------------------------------

def test_openai_extracts_text():
    response = {"choices": [{"message": {"content": "hello"}}]}
    assert OpenAICompatibleProvider._extract_text(response) == "hello"


def test_openai_extracts_empty_text_for_null_content():
    response = {"choices": [{"message": {"content": None}}]}
    assert OpenAICompatibleProvider._extract_text(response) == ""


def test_openai_extract_text_rejects_malformed_responses():
    with pytest.raises(LLMError):
        OpenAICompatibleProvider._extract_text({"choices": []})


def test_openai_extracts_text_and_tool_calls():
    response = {"choices": [{"message": {
        "content": "hi",
        "tool_calls": [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}],
    }}]}
    text, calls = OpenAICompatibleProvider._extract_text_and_tools(response)
    assert text == "hi"
    assert calls == [{"id": "c1", "function": {"name": "f", "arguments": "{}"}}]


def test_openai_extracts_tool_calls_when_content_is_absent():
    response = {"choices": [{"message": {"tool_calls": [{"id": "c1"}]}}]}
    text, calls = OpenAICompatibleProvider._extract_text_and_tools(response)
    assert text == ""
    assert calls == [{"id": "c1"}]


def test_openai_extract_text_and_tools_rejects_malformed_responses():
    with pytest.raises(LLMError):
        OpenAICompatibleProvider._extract_text_and_tools({})


# -- Ollama: message conversion and payload ---------------------------------

def test_ollama_converts_messages_to_a_prompt():
    prompt = OllamaProvider._convert_messages([
        {"role": "system", "content": "be brief"},
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ])
    assert prompt == "<|system|>\nbe brief\n\n<|user|>\nhello\n\n<|assistant|>\nhi"


def test_ollama_keeps_unknown_roles_as_plain_content():
    prompt = OllamaProvider._convert_messages([{"role": "wizard", "content": "abracadabra"}])
    assert prompt == "abracadabra"


def test_ollama_payload_has_the_required_fields():
    provider = OllamaProvider(model="llama3")
    payload = provider._build_chat_payload([{"role": "user", "content": "hi"}], 0.3, 256)
    assert payload == {
        "model": "llama3",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": False,
        "options": {"temperature": 0.3, "num_predict": 256},
    }


def test_ollama_payload_carries_extra_options():
    provider = OllamaProvider(model="llama3", num_ctx=8192, keep_alive="5m")
    payload = provider._build_chat_payload([], 0.3, 256, stream=True)
    assert payload["stream"] is True
    assert payload["options"]["num_ctx"] == 8192
    assert payload["options"]["keep_alive"] == "5m"
