#!/usr/bin/env python3
"""
git-agent — API-agnostic autonomous git-native agent.

Usage:
    python -m git_agent                # Full autonomous session
    python -m git_agent observe        # Only observe fleet state
    python -m git_agent plan           # Only plan (dry-run)
    python -m git_agent bootstrap      # First-run setup
    python -m git_agent version        # Print version
"""

import argparse
import logging
import os
import sys

from git_agent import __version__

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("git-agent")


def find_config() -> str:
    """Find configuration file."""
    # 1. Explicit path via env var
    env_path = os.environ.get("GIT_AGENT_CONFIG")
    if env_path and os.path.isfile(env_path):
        return env_path

    # 2. ~/.git-agent/config.yaml
    home_config = os.path.expanduser("~/.git-agent/config.yaml")
    if os.path.isfile(home_config):
        return home_config

    # 3. ./config.yaml in cwd
    if os.path.isfile("config.yaml"):
        return "config.yaml"

    # 4. Not found
    return ""


def cmd_bootstrap(args):
    """Run first-time bootstrap."""
    from git_agent import create_provider
    from git_agent.agent import Agent
    from git_agent.config import load_config
    from git_agent.github.client import GitHubAPIClient

    config_path = find_config()
    if not config_path:
        logger.error(
            "No configuration found. Run the setup wizard first:\n"
            "  python onboarding/config_wizard.py\n"
            "Or set GIT_AGENT_CONFIG=/path/to/config.yaml"
        )
        sys.exit(1)

    config = load_config(config_path)
    logger.info("Bootstrapping agent %s...", config.vessel_repo or "(no vessel repo)")

    gh = GitHubAPIClient(token=config.github_token)
    agent = Agent(
        config=config,
        llm=create_provider(config),
        github=gh,
    )
    agent.bootstrap()
    logger.info("Bootstrap complete. Vessel initialized at %s", agent.vessel.vessel_dir)


def cmd_observe(args):
    """Observe fleet state without executing."""
    from git_agent.config import load_config
    from git_agent.fleet.reader import FleetReader
    from git_agent.github.client import GitHubAPIClient

    config_path = find_config()
    if not config_path:
        logger.error("No configuration found.")
        sys.exit(1)

    config = load_config(config_path)
    gh = GitHubAPIClient(token=config.github_token)

    reader = FleetReader(gh, config.fleet_org or "")

    logger.info("Observing fleet state for org: %s", config.fleet_org or "(user repos)")

    # Read tasks
    tasks = reader.read_tasks()
    logger.info("Found %d open tasks", len(tasks))
    for task in tasks[:10]:
        logger.info("  [%s] %s — %s (priority: %s)", task.id, task.repo, task.task, task.priority)

    # Read bottles
    bottles = reader.read_bottles()
    logger.info("Found %d bottles", len(bottles))
    for bottle in bottles[:5]:
        logger.info("  From %s: %s", bottle.sender or "?", bottle.content[:60])

    # Read fleet status
    fleet = reader.read_fleet_status()
    logger.info("Active vessels: %d", len(fleet.agents))

    logger.info("Observation complete.")


def cmd_plan(args):
    """Plan tasks without executing (dry run)."""
    from git_agent.config import load_config
    from git_agent.fleet.planner import FleetPlanner
    from git_agent.fleet.reader import FleetReader
    from git_agent.github.client import GitHubAPIClient

    config_path = find_config()
    if not config_path:
        logger.error("No configuration found.")
        sys.exit(1)

    config = load_config(config_path)
    gh = GitHubAPIClient(token=config.github_token)

    reader = FleetReader(gh, config.fleet_org or "")
    planner = FleetPlanner()

    scored = planner.score_all_tasks(reader.read_tasks())[: args.max_tasks]
    logger.info("Generated plan with %d tasks:", len(scored))
    for st in scored:
        logger.info(
            "  [%s] %s — %s (score: %.1f, repo: %s)",
            st.task.id,
            st.task.task,
            st.task.priority,
            st.score,
            st.task.repo,
        )

    order = planner.generate_execution_order(scored)
    if order:
        logger.info("Execution order: %s", " → ".join(s.task.id for s in order))


def cmd_run(args):
    """Run full autonomous agent session."""
    from git_agent import create_provider
    from git_agent.agent import Agent
    from git_agent.config import load_config
    from git_agent.github.client import GitHubAPIClient
    from git_agent.vessel import VesselManager

    config_path = find_config()
    if not config_path:
        logger.error(
            "No configuration found. Run the setup wizard first:\n"
            "  python onboarding/config_wizard.py"
        )
        sys.exit(1)

    config = load_config(config_path)
    logger.info("Starting agent session for %s", config.vessel_repo or "(no vessel repo)")
    logger.info("LLM provider: %s (model: %s)", config.llm_provider, config.llm_model)

    # Create dependencies
    gh = GitHubAPIClient(token=config.github_token)
    vessel = VesselManager(config=config)

    try:
        # Create and run agent
        agent = Agent(
            config=config,
            llm=create_provider(config),
            github=gh,
            vessel=vessel,
        )
        for round_no in range(1, args.max_rounds + 1):
            if args.dry_run:
                agent.observe()
                plan = agent.plan()
                logger.info(
                    "Round %d: planned %d tasks (dry run — nothing executed)",
                    round_no,
                    len(plan.tasks),
                )
                for task in plan.tasks[: args.max_tasks]:
                    logger.info(
                        "  [%s] %s (priority: %s)",
                        task.id,
                        task.description,
                        task.priority,
                    )
                continue
            logger.info("Round %d/%d", round_no, args.max_rounds)
            agent.run(max_tasks=args.max_tasks)
    except KeyboardInterrupt:
        logger.info("Agent interrupted by user. Saving state...")
        agent.reflect()
    except Exception as e:
        logger.error("Agent session failed: %s", e, exc_info=True)
        sys.exit(1)

    logger.info("Session complete.")


def main():
    parser = argparse.ArgumentParser(
        prog="git-agent",
        description="API-agnostic autonomous git-native agent",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # run
    run_parser = subparsers.add_parser("run", help="Run full autonomous session")
    run_parser.add_argument("--max-tasks", type=int, default=10, help="Max tasks per session")
    run_parser.add_argument("--max-rounds", type=int, default=5, help="Max planning rounds")
    run_parser.add_argument("--work-dir", default="./workspace", help="Working directory")
    run_parser.add_argument("--dry-run", action="store_true", help="Plan without executing")

    # observe
    subparsers.add_parser("observe", help="Observe fleet state")

    # plan
    plan_parser = subparsers.add_parser("plan", help="Plan tasks (dry run)")
    plan_parser.add_argument("--max-tasks", type=int, default=10, help="Max tasks to plan")

    # bootstrap
    subparsers.add_parser("bootstrap", help="First-run setup")

    args = parser.parse_args()

    if args.command == "bootstrap":
        cmd_bootstrap(args)
    elif args.command == "observe":
        cmd_observe(args)
    elif args.command == "plan":
        cmd_plan(args)
    elif args.command == "run" or args.command is None:
        cmd_run(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
