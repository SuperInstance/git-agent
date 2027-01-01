"""Tests for the LLM provider factory in git_agent.create_provider.

The factory has one branch per provider family; each branch is checked for the
provider class it builds and the credentials/model it hands over, plus the
error paths for an unknown provider and for a missing optional dependency.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent import create_provider
from git_agent.llm.anthropic import AnthropicProvider
from git_agent.llm.base import ProviderNotFoundError
from git_agent.llm.mock import MockProvider
from git_agent.llm.ollama import OllamaProvider
from git_agent.llm.openai_compat import OpenAICompatibleProvider
from git_agent.llm.proxy import ProxyProvider


def make_config(omit: tuple = (), **overrides):
    """Build a minimal config object with the attributes the factory reads.

    Names listed in *omit* are left off the object entirely, which exercises
    the getattr defaults in the factory.
    """
    values = {
        "llm_provider": "openai",
        "llm_api_key": "key-123",
        "llm_model": None,
        "llm_api_base": None,
        "llm_proxy_url": None,
        "llm_providers": {},
    }
    values.update(overrides)
    config = SimpleNamespace(**values)
    for name in omit:
        delattr(config, name)
    return config


class TestCreateProviderBranches:
    """One branch per supported provider family."""

    def test_openai_branch_builds_openai_compatible_provider(self):
        provider = create_provider(make_config(
            llm_provider="openai", llm_api_key="sk-abc", llm_model="gpt-4o",
        ))

        assert isinstance(provider, OpenAICompatibleProvider)
        assert provider.model == "gpt-4o"
        assert provider.api_key == "sk-abc"

    def test_openai_branch_defaults_the_model(self):
        provider = create_provider(make_config(omit=("llm_model",), llm_provider="openai"))

        assert provider.model == "gpt-4"

    def test_openai_branch_without_api_key_uses_empty_string(self):
        provider = create_provider(make_config(llm_provider="openai", llm_api_key=None))

        assert provider.api_key == ""

    def test_anthropic_branch_builds_anthropic_provider(self):
        provider = create_provider(make_config(
            llm_provider="anthropic", llm_api_key="ak-1", llm_model="claude-3-5-haiku-20241022",
        ))

        assert isinstance(provider, AnthropicProvider)
        assert provider.model == "claude-3-5-haiku-20241022"
        assert provider.api_key == "ak-1"

    def test_anthropic_branch_defaults_the_model(self):
        provider = create_provider(make_config(
            omit=("llm_model",), llm_provider="anthropic",
        ))

        assert provider.model == "claude-3-sonnet-20240229"

    def test_ollama_branch_builds_ollama_provider(self):
        provider = create_provider(make_config(
            llm_provider="ollama", llm_model="mistral",
        ))

        assert isinstance(provider, OllamaProvider)
        assert provider.model == "mistral"
        assert provider.base_url == "http://localhost:11434"

    def test_proxy_branch_builds_proxy_provider(self):
        provider = create_provider(make_config(
            llm_provider="proxy",
            llm_proxy_url="https://proxy.example.com/v1",
            llm_api_key="pk-1",
            llm_model="llama3",
        ))

        assert isinstance(provider, ProxyProvider)
        assert provider.proxy_url == "https://proxy.example.com/v1"
        assert provider.api_key == "pk-1"
        assert provider.model == "llama3"

    def test_mock_branch_builds_mock_provider(self):
        provider = create_provider(make_config(llm_provider="mock"))

        assert isinstance(provider, MockProvider)

    def test_provider_name_defaults_to_openai(self):
        provider = create_provider(make_config(omit=("llm_provider",)))

        assert isinstance(provider, OpenAICompatibleProvider)


class TestCreateProviderErrors:
    """The errors the factory raises."""

    def test_unknown_provider_raises_provider_not_found(self):
        with pytest.raises(ProviderNotFoundError) as excinfo:
            create_provider(make_config(llm_provider="nope"))

        assert "Unknown provider: nope" in str(excinfo.value)

    def test_missing_optional_dependency_raises_provider_not_found(self, monkeypatch):
        # A None entry in sys.modules makes the import fail with ImportError.
        monkeypatch.setitem(sys.modules, "git_agent.llm.mock", None)

        with pytest.raises(ProviderNotFoundError) as excinfo:
            create_provider(make_config(llm_provider="mock"))

        message = str(excinfo.value)
        assert "requires extra dependencies" in message
        assert "pip install git-agent[mock]" in message
