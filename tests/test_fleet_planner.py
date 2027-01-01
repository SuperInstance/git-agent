"""Tests for FleetPlanner -- task scoring, matching, dependencies and balancing.

Covers the compatibility scoring branches, dependency detection, execution
ordering (including the capacity limits), conversion into a Plan and the
workload distribution across agents.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.agent import TaskPriority
from git_agent.fleet.planner import AgentCapabilities, FleetPlanner
from git_agent.fleet.reader import FleetTask


def make_task(task_id="T1", repo="repo1", task="Fix a thing", skills=None,
              priority=TaskPriority.MEDIUM, effort="medium", impact="medium"):
    return FleetTask(
        id=task_id,
        repo=repo,
        task=task,
        skills=list(skills or []),
        priority=priority,
        effort=effort,
        impact=impact,
    )


class TestMatchTaskToAgent:
    """Compatibility scoring between a task and this agent."""

    def test_no_information_scores_neutral(self):
        planner = FleetPlanner(agent_skills=[])

        assert planner.match_task_to_agent(make_task()) == 0.5

    def test_task_without_skills_scores_low(self):
        planner = FleetPlanner(agent_skills=["python"])

        assert planner.match_task_to_agent(make_task(skills=[])) == 0.3

    def test_direct_overlap_scores_by_ratio(self):
        planner = FleetPlanner(agent_skills=["python", "rust"])

        assert planner.match_task_to_agent(make_task(skills=["python"])) == 1.0
        assert planner.match_task_to_agent(
            make_task(skills=["python", "rust", "go"])
        ) == pytest.approx(2 / 3)

    def test_keyword_match_scores_partial(self):
        planner = FleetPlanner(agent_skills=["python"])

        # "py" is a python keyword but is not the skill name itself.
        assert planner.match_task_to_agent(make_task(skills=["py"])) == 0.7

    def test_no_match_scores_lowest(self):
        planner = FleetPlanner(agent_skills=["python"])

        assert planner.match_task_to_agent(
            make_task(task="rewrite the scheduler", skills=["zig"])
        ) == 0.1

    def test_filter_compatible_tasks_applies_the_threshold(self):
        planner = FleetPlanner(agent_skills=["python"])
        tasks = [
            make_task("T1", skills=["python"]),
            make_task("T2", skills=["zig"]),
        ]

        compatible = planner.filter_compatible_tasks(tasks, min_score=0.5)

        assert [t.id for t in compatible] == ["T1"]


class TestDependenciesAndOrder:
    """Dependency detection and execution ordering."""

    def test_dependencies_are_detected_inside_a_repo(self):
        planner = FleetPlanner()
        tasks = [
            make_task("T1", repo="repo1", skills=["python"], priority=TaskPriority.CRITICAL),
            make_task("T2", repo="repo1", skills=["python"], priority=TaskPriority.LOW),
        ]

        deps = planner.detect_dependencies(tasks)

        assert deps == {"T2": ["T1"]}

    def test_unrelated_skills_do_not_create_a_dependency(self):
        planner = FleetPlanner()
        tasks = [
            make_task("T1", repo="repo1", skills=["python"], priority=TaskPriority.CRITICAL),
            make_task("T2", repo="repo1", skills=["rust"], priority=TaskPriority.LOW),
        ]

        assert planner.detect_dependencies(tasks) == {}

    def test_tasks_in_different_repos_are_independent(self):
        planner = FleetPlanner()
        tasks = [
            make_task("T1", repo="repo1", skills=["python"], priority=TaskPriority.CRITICAL),
            make_task("T2", repo="repo2", skills=["python"], priority=TaskPriority.LOW),
        ]

        assert planner.detect_dependencies(tasks) == {}

    def test_execution_order_respects_dependencies(self):
        planner = FleetPlanner()
        tasks = [
            make_task("T1", repo="repo1", skills=["python"], priority=TaskPriority.CRITICAL),
            make_task("T2", repo="repo1", skills=["python"], priority=TaskPriority.LOW),
        ]

        ordered = planner.generate_execution_order(tasks)

        assert [st.task.id for st in ordered] == ["T1", "T2"]
        assert [st.execution_order for st in ordered] == [1, 2]

    def test_execution_order_is_limited_by_available_time(self):
        planner = FleetPlanner()
        tasks = [make_task(f"T{i}") for i in range(5)]

        ordered = planner.generate_execution_order(tasks, available_time=2)

        assert len(ordered) == 2

    def test_execution_order_is_limited_by_agent_capacity(self):
        planner = FleetPlanner(max_concurrent=1)
        tasks = [make_task(f"T{i}") for i in range(5)]

        assert len(planner.generate_execution_order(tasks)) == 1

    def test_a_fully_loaded_agent_does_not_truncate_the_plan(self):
        planner = FleetPlanner(max_concurrent=1)
        planner.agent_capabilities.current_load = 1
        tasks = [make_task("T1"), make_task("T2")]

        # With no free slots the plan is not truncated at all.
        assert len(planner.generate_execution_order(tasks)) == 2


class TestScoring:
    """Score computation and skill bonuses."""

    def test_score_uses_priority_impact_and_effort(self):
        planner = FleetPlanner()

        assert planner.score_task(make_task(
            priority=TaskPriority.CRITICAL, impact="high", effort="low"
        )) == 90.0
        assert planner.score_task(make_task(
            priority=TaskPriority.LOW, impact="low", effort="high"
        )) == 2.0

    def test_unknown_effort_and_impact_use_the_default(self):
        planner = FleetPlanner()

        assert planner.score_task(make_task(priority=TaskPriority.MEDIUM,
                                            impact="enormous", effort="enormous")) == 16.0

    def test_skill_match_bonus_is_proportional_to_the_task_skills(self):
        planner = FleetPlanner(agent_skills=["python"])
        task = make_task(task="write python code", skills=["python", "pytest"])

        bonus = planner._compute_skill_match(task)

        # One of the two task skills matched -> half of the 5 point bonus.
        assert bonus == 2.5

    def test_skill_match_bonus_is_capped_at_five(self):
        planner = FleetPlanner(agent_skills=["python"])
        task = make_task(task="write python code", skills=["python"])

        assert planner._compute_skill_match(task) == 5.0

    def test_skill_match_is_zero_without_agent_skills(self):
        planner = FleetPlanner(agent_skills=[])

        assert planner._compute_skill_match(make_task(skills=["python"])) == 0.0

    def test_skill_match_is_zero_when_nothing_matches(self):
        planner = FleetPlanner(agent_skills=["python"])

        assert planner._compute_skill_match(make_task(task="spreadsheets",
                                                       skills=["excel"])) == 0.0

    def test_scored_tasks_are_sorted_by_combined_score(self):
        planner = FleetPlanner(agent_skills=["python"])
        tasks = [
            make_task("T1", priority=TaskPriority.LOW, skills=["python"]),
            make_task("T2", priority=TaskPriority.CRITICAL, skills=["python"]),
        ]

        scored = planner.score_all_tasks(tasks)

        assert [st.task.id for st in scored] == ["T2", "T1"]


class TestToPlan:
    """Conversion of scored tasks into an agent Plan."""

    def test_to_plan_carries_the_task_fields(self):
        planner = FleetPlanner()
        scored = planner.score_all_tasks([
            make_task("T1", repo="repo1", task="Fix it", priority=TaskPriority.HIGH),
        ])

        plan = planner.to_plan(scored)

        assert len(plan.tasks) == 1
        task = plan.tasks[0]
        assert task.id == "T1"
        assert task.description == "Fix it"
        assert task.priority == TaskPriority.HIGH
        assert task.repo == "repo1"
        assert task.effort_estimate == "medium"
        assert task.impact_estimate == "medium"
        assert "score" in task.metadata
        assert "skill_match" in task.metadata

    def test_to_plan_leaves_the_repo_empty_when_unset(self):
        planner = FleetPlanner()
        scored = planner.score_all_tasks([make_task("T1", repo="")])

        assert planner.to_plan(scored).tasks[0].repo is None


class TestBalanceWorkload:
    """Distribution of tasks across agents."""

    def test_tasks_go_to_the_best_matching_agent(self):
        planner = FleetPlanner()
        agents = [
            AgentCapabilities(name="pythonista", skills=["python"], max_concurrent=2),
            AgentCapabilities(name="rustacean", skills=["rust"], max_concurrent=2),
        ]
        tasks = [
            make_task("T1", skills=["python"], priority=TaskPriority.CRITICAL),
            make_task("T2", skills=["rust"], priority=TaskPriority.CRITICAL),
        ]

        assignments = planner.balance_workload(tasks, agents)

        assert [t.id for t in assignments["pythonista"]] == ["T1"]
        assert [t.id for t in assignments["rustacean"]] == ["T2"]

    def test_agents_at_capacity_are_skipped(self):
        planner = FleetPlanner()
        agents = [
            AgentCapabilities(name="busy", skills=["python"], max_concurrent=1),
            AgentCapabilities(name="idle", skills=["python"], max_concurrent=1),
        ]
        tasks = [make_task(f"T{i}", skills=["python"]) for i in range(2)]

        assignments = planner.balance_workload(tasks, agents)

        assert len(assignments["busy"]) == 1
        assert len(assignments["idle"]) == 1

    def test_no_agents_means_no_assignments(self):
        planner = FleetPlanner()

        assert planner.balance_workload([make_task()], []) == {}
