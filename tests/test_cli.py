"""
Behavioral tests for the CLI entry point (git_agent.__main__).

Covers configuration discovery, the "no configuration -> exit 1" guard that
every subcommand shares, and argument dispatch. Offline by construction:
nothing here reaches GitHub or an LLM.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import ClassVar

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent import __main__ as cli


@pytest.fixture()
def isolated(monkeypatch, tmp_path):
    """Config discovery sees nothing but what the test creates."""
    home = tmp_path / "home"
    cwd = tmp_path / "cwd"
    home.mkdir()
    cwd.mkdir()
    monkeypatch.delenv("GIT_AGENT_CONFIG", raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.chdir(cwd)
    return tmp_path


# -- configuration discovery ------------------------------------------------

def test_find_config_prefers_environment_variable(isolated, monkeypatch):
    explicit = isolated / "explicit.yaml"
    explicit.write_text("agent_name: x\n")
    monkeypatch.setenv("GIT_AGENT_CONFIG", str(explicit))
    assert cli.find_config() == str(explicit)


def test_find_config_ignores_missing_environment_file(isolated, monkeypatch):
    monkeypatch.setenv("GIT_AGENT_CONFIG", str(isolated / "nope.yaml"))
    assert cli.find_config() == ""


def test_find_config_falls_back_to_home_config(isolated):
    home_config = isolated / "home" / ".git-agent" / "config.yaml"
    home_config.parent.mkdir(parents=True)
    home_config.write_text("agent_name: x\n")
    assert cli.find_config() == str(home_config)


def test_find_config_falls_back_to_cwd_config(isolated):
    (isolated / "cwd" / "config.yaml").write_text("agent_name: x\n")
    assert cli.find_config() == "config.yaml"


def test_find_config_returns_empty_when_nothing_exists(isolated):
    assert cli.find_config() == ""


def test_home_config_wins_over_cwd_config(isolated):
    home_config = isolated / "home" / ".git-agent" / "config.yaml"
    home_config.parent.mkdir(parents=True)
    home_config.write_text("agent_name: home\n")
    (isolated / "cwd" / "config.yaml").write_text("agent_name: cwd\n")
    assert cli.find_config() == str(home_config)


# -- the "no configuration" guard -------------------------------------------

@pytest.mark.parametrize("command", ["cmd_bootstrap", "cmd_observe", "cmd_plan", "cmd_run"])
def test_subcommand_without_config_exits(isolated, monkeypatch, command):
    monkeypatch.setattr(cli, "find_config", lambda: "")
    with pytest.raises(SystemExit) as exc:
        getattr(cli, command)(None)
    assert exc.value.code == 1


# -- argument dispatch -------------------------------------------------------

def _record(monkeypatch, name):
    calls = []
    monkeypatch.setattr(cli, name, lambda args: calls.append(args))
    return calls


def test_main_dispatches_run(monkeypatch):
    calls = _record(monkeypatch, "cmd_run")
    monkeypatch.setattr(sys, "argv", ["git-agent", "run", "--max-tasks", "3"])
    cli.main()
    assert len(calls) == 1
    assert calls[0].max_tasks == 3
    assert calls[0].max_rounds == 5
    assert calls[0].dry_run is False


def test_main_dispatches_run_with_dry_run(monkeypatch):
    calls = _record(monkeypatch, "cmd_run")
    monkeypatch.setattr(sys, "argv", ["git-agent", "run", "--dry-run", "--work-dir", "/tmp/w"])
    cli.main()
    assert calls[0].dry_run is True
    assert calls[0].work_dir == "/tmp/w"


def test_main_dispatches_observe(monkeypatch):
    calls = _record(monkeypatch, "cmd_observe")
    monkeypatch.setattr(sys, "argv", ["git-agent", "observe"])
    cli.main()
    assert len(calls) == 1


def test_main_dispatches_plan(monkeypatch):
    calls = _record(monkeypatch, "cmd_plan")
    monkeypatch.setattr(sys, "argv", ["git-agent", "plan", "--max-tasks", "7"])
    cli.main()
    assert calls[0].max_tasks == 7


def test_main_dispatches_bootstrap(monkeypatch):
    calls = _record(monkeypatch, "cmd_bootstrap")
    monkeypatch.setattr(sys, "argv", ["git-agent", "bootstrap"])
    cli.main()
    assert len(calls) == 1


def test_main_without_command_runs_a_session(monkeypatch):
    calls = _record(monkeypatch, "cmd_run")
    monkeypatch.setattr(sys, "argv", ["git-agent"])
    cli.main()
    assert len(calls) == 1


def test_main_rejects_unknown_command(monkeypatch):
    calls = _record(monkeypatch, "cmd_run")
    monkeypatch.setattr(sys, "argv", ["git-agent", "teleport"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 2  # argparse rejects the choice
    assert calls == []


def test_main_version_flag_exits_zero(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["git-agent", "--version"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    assert cli.__version__ in capsys.readouterr().out


# -- happy paths: the CLI wires the real components together ---------------

class FakeAgent:
    """Stands in for git_agent.agent.Agent."""

    instances: ClassVar[list[FakeAgent]] = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = []
        self.vessel = type("V", (), {"vessel_dir": "/tmp/vessel"})()
        FakeAgent.instances.append(self)

    def bootstrap(self):
        self.calls.append("bootstrap")

    def run(self, max_tasks=10):
        self.calls.append(("run", max_tasks))

    def observe(self):
        self.calls.append("observe")

    def plan(self):
        self.calls.append("plan")
        return type("P", (), {"tasks": []})()

    def reflect(self):
        self.calls.append("reflect")


class FakeReader:
    """Stands in for git_agent.fleet.reader.FleetReader."""

    def __init__(self, github, fleet_org, index_repo="oracle1-index"):
        self.github = github
        self.fleet_org = fleet_org

    def read_tasks(self):
        return [type("T", (), {"id": "T1", "repo": "o/r", "task": "Fix bug",
                               "priority": "high"})()]

    def read_bottles(self, repo=None):
        return [type("B", (), {"sender": "Agent A", "content": "Hello"})()]

    def read_fleet_status(self):
        return type("S", (), {"agents": [{"name": "a"}]})()


class FakePlanner:
    """Stands in for git_agent.fleet.planner.FleetPlanner."""

    def __init__(self, *args, **kwargs):
        pass

    def score_all_tasks(self, tasks):
        return [type("S", (), {"task": t, "score": 1.5})() for t in tasks]

    def generate_execution_order(self, scored):
        return scored


@pytest.fixture()
def wired(monkeypatch):
    """Stub every external dependency of the CLI commands."""
    import git_agent
    import git_agent.agent
    import git_agent.config
    import git_agent.fleet.planner
    import git_agent.fleet.reader
    import git_agent.github.client
    import git_agent.vessel

    config = type("C", (), {
        "github_token": "tok",
        "llm_provider": "mock",
        "llm_model": "mock-model",
        "fleet_org": "myorg",
        "vessel_repo": "myorg/vessel",
    })()

    monkeypatch.setattr(cli, "find_config", lambda: "/tmp/config.yaml")
    monkeypatch.setattr(git_agent.config, "load_config", lambda path: config)
    monkeypatch.setattr(git_agent.github.client, "GitHubAPIClient",
                        lambda **kwargs: type("G", (), {"token": kwargs.get("token")})())
    monkeypatch.setattr(git_agent, "create_provider", lambda cfg: "llm")
    monkeypatch.setattr(git_agent.vessel, "VesselManager",
                        lambda **kwargs: type("V", (), {"vessel_dir": "/tmp/vessel"})())
    monkeypatch.setattr(git_agent.fleet.reader, "FleetReader", FakeReader)
    monkeypatch.setattr(git_agent.fleet.planner, "FleetPlanner", FakePlanner)
    FakeAgent.instances = []
    monkeypatch.setattr(git_agent.agent, "Agent", FakeAgent)
    return config


def test_bootstrap_creates_the_agent_and_bootstraps(wired):
    cli.cmd_bootstrap(None)
    agent = FakeAgent.instances[-1]
    assert agent.calls == ["bootstrap"]
    assert agent.kwargs["github"] is not None
    assert agent.kwargs["llm"] == "llm"


def test_observe_reads_tasks_bottles_and_status(wired, caplog):
    with caplog.at_level("INFO", logger="git-agent"):
        cli.cmd_observe(None)
    text = caplog.text
    assert "Found 1 open tasks" in text
    assert "Found 1 bottles" in text
    assert "Active vessels: 1" in text


def test_plan_scores_the_open_tasks(wired, caplog):
    with caplog.at_level("INFO", logger="git-agent"):
        cli.cmd_plan(type("A", (), {"max_tasks": 5})())
    text = caplog.text
    assert "Generated plan with 1 tasks" in text
    assert "T1" in text
    assert "Execution order: T1" in text


def test_plan_limits_the_number_of_tasks(wired, caplog):
    with caplog.at_level("INFO", logger="git-agent"):
        cli.cmd_plan(type("A", (), {"max_tasks": 0})())
    assert "Generated plan with 0 tasks" in caplog.text


def test_run_executes_one_round_per_round(wired):
    cli.cmd_run(type("A", (), {"max_tasks": 3, "max_rounds": 2, "dry_run": False,
                               "work_dir": "/tmp/work"})())
    agent = FakeAgent.instances[-1]
    assert agent.calls == [("run", 3), ("run", 3)]


def test_run_dry_run_plans_but_does_not_execute(wired, caplog):
    with caplog.at_level("INFO", logger="git-agent"):
        cli.cmd_run(type("A", (), {"max_tasks": 3, "max_rounds": 1, "dry_run": True,
                                   "work_dir": "/tmp/work"})())
    agent = FakeAgent.instances[-1]
    assert agent.calls == ["observe", "plan"]
    assert "dry run" in caplog.text


def test_run_reports_failure_and_exits_nonzero(wired, monkeypatch):
    def boom(**kwargs):
        raise RuntimeError("nope")

    monkeypatch.setattr("git_agent.agent.Agent", boom)
    with pytest.raises(SystemExit) as exc:
        cli.cmd_run(type("A", (), {"max_tasks": 1, "max_rounds": 1, "dry_run": False,
                                   "work_dir": "/tmp/work"})())
    assert exc.value.code == 1
