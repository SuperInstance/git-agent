"""
git_agent.fleet — Fleet coordination modules.

Provides tools for reading fleet state, planning tasks, executing
work in parallel, inter-agent communication, and cross-repo research.
"""

from .communicator import FleetCommunicator
from .executor import TaskExecutor
from .planner import FleetPlanner
from .reader import FleetReader
from .researcher import FleetResearcher

__all__ = [
    "FleetCommunicator",
    "FleetPlanner",
    "FleetReader",
    "FleetResearcher",
    "TaskExecutor",
]
