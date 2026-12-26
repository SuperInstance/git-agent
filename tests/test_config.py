"""
Behavioral tests for configuration loading (git_agent.config).

Covers the three file formats, validation, type coercion, environment
overrides and the extra-LLM-provider section. Deterministic: the environment
is cleared before every test so the machine running it cannot change the
outcome.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.config import (
    AgentConfig,
    ConfigError,
    from_dict,
    load_config,
    load_config_file,
)

ENV_NAMES = [
    "GITHUB_TOKEN",
    "LLM_PROVIDER",
    "LLM_API_KEY",
    "LLM_PROXY_URL",
    "LLM_API_BASE",
    "LLM_MODEL",
    "LLM_TEMPERATURE",
    "LLM_MAX_TOKENS",
    "FLEET_ORG",
    "VESSEL_REPO",
    "MAX_PARALLEL_AGENTS",
    "WORK_HOURS",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    """No ambient environment may influence a config test."""
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(f"GIT_AGENT_{name}", raising=False)


MINIMAL = {
    "github_token": "ghp_x",
    "llm_provider": "openai",
    "llm_api_key": "sk-x",
}


# -- file loading ------------------------------------------------------------

def test_yaml_is_loaded(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("github_token: ghp_x\nllm_provider: openai\nllm_api_key: sk-x\n")
    assert load_config_file(path) == MINIMAL


def test_json_is_loaded(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(MINIMAL))
    assert load_config_file(path) == MINIMAL


def test_toml_is_loaded(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('github_token = "ghp_x"\nllm_provider = "openai"\nllm_api_key = "sk-x"\n')
    assert load_config_file(path) == MINIMAL


def test_toml_under_a_tool_section_is_loaded(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[tool.git_agent]\ngithub_token = "ghp_x"\nllm_provider = "openai"\nllm_api_key = "sk-x"\n')
    assert load_config_file(path) == MINIMAL


def test_missing_file_is_an_error(tmp_path):
    with pytest.raises(ConfigError):
        load_config_file(tmp_path / "nope.yaml")


def test_a_directory_is_not_a_config_file(tmp_path):
    with pytest.raises(ConfigError):
        load_config_file(tmp_path)


def test_an_unknown_extension_is_an_error(tmp_path):
    path = tmp_path / "config.ini"
    path.write_text("[x]\n")
    with pytest.raises(ConfigError):
        load_config_file(path)


# -- validation --------------------------------------------------------------

def test_missing_required_fields_are_reported():
    with pytest.raises(ConfigError) as exc:
        from_dict({})
    assert "github_token" in str(exc.value)
    assert "llm_provider" in str(exc.value)


def test_a_llm_key_or_proxy_is_required():
    with pytest.raises(ConfigError) as exc:
        from_dict({"github_token": "ghp_x", "llm_provider": "openai"})
    assert "llm_api_key" in str(exc.value)


def test_a_proxy_url_is_enough():
    config = from_dict({
        "github_token": "ghp_x",
        "llm_provider": "openai",
        "llm_proxy_url": "http://proxy.test",
    })
    assert config.llm_proxy_url == "http://proxy.test"


def test_numbers_are_coerced_from_strings():
    config = from_dict({**MINIMAL, "max_parallel_agents": "8", "llm_temperature": "0.25"})
    assert config.max_parallel_agents == 8
    assert config.llm_temperature == 0.25


def test_a_non_numeric_integer_is_an_error():
    with pytest.raises(ConfigError):
        from_dict({**MINIMAL, "max_parallel_agents": "many"})


def test_a_non_numeric_float_is_an_error():
    with pytest.raises(ConfigError):
        from_dict({**MINIMAL, "llm_temperature": "hot"})


# -- environment overrides ---------------------------------------------------

def test_the_environment_overrides_the_file(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_from_env")
    monkeypatch.setenv("LLM_MODEL", "gpt-4o")
    config = from_dict(dict(MINIMAL))
    assert config.github_token == "ghp_from_env"
    assert config.llm_model == "gpt-4o"


def test_the_git_agent_prefixed_environment_is_used(monkeypatch):
    monkeypatch.setenv("GIT_AGENT_GITHUB_TOKEN", "ghp_prefixed")
    config = from_dict(dict(MINIMAL))
    assert config.github_token == "ghp_prefixed"


# -- extra providers ---------------------------------------------------------

def test_extra_providers_are_parsed():
    config = from_dict({
        **MINIMAL,
        "llm_providers": {
            "local": {"api_base": "http://localhost:11434", "model": "llama3", "weight": 2},
        },
    })
    provider = config.extra_llm_providers["local"]
    assert provider.api_base == "http://localhost:11434"
    assert provider.model == "llama3"
    assert provider.extra == {"weight": 2}


def test_a_non_dict_provider_section_is_ignored():
    config = from_dict({**MINIMAL, "llm_providers": "nope"})
    assert config.extra_llm_providers == {}


# -- load_config -------------------------------------------------------------

def test_load_config_reads_the_given_path(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("github_token: ghp_x\nllm_provider: openai\nllm_api_key: sk-x\n")
    config = load_config(path)
    assert isinstance(config, AgentConfig)
    assert config.github_token == "ghp_x"


def test_load_config_finds_config_yaml_in_the_working_directory(tmp_path, monkeypatch):
    (tmp_path / "config.yaml").write_text(
        "github_token: ghp_x\nllm_provider: openai\nllm_api_key: sk-x\n"
    )
    monkeypatch.chdir(tmp_path)
    assert load_config().github_token == "ghp_x"


def test_the_primary_llm_helper_describes_the_provider():
    config = from_dict({**MINIMAL, "llm_model": "gpt-4o"})
    primary = config.primary_llm
    assert primary.name == "openai"
    assert primary.model == "gpt-4o"
    assert primary.api_key == "sk-x"
