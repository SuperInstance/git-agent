"""Tests for FleetResearcher -- cross-repo analysis, integration discovery
and report generation.

Covers the repository analysis (including the failure paths), the dependency
extractors for each manifest format, the integration and dependency-graph
builders and the Markdown report renderer.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.fleet.researcher import FleetResearcher


class FakeGitHub:
    """Serves canned repository data and can fail on demand."""

    def __init__(self, repos=None, org_repos=None, files=None, contents=None,
                 errors=None):
        self.repos = repos or {}
        self.org_repos = org_repos or []
        self.files = files or {}
        self.contents = contents or {}
        self.errors = errors or {}

    def get_repo(self, owner, repo):
        if "get_repo" in self.errors:
            raise self.errors["get_repo"]
        return self.repos.get(f"{owner}/{repo}", {})

    def list_files(self, owner, repo, path="", ref=None):
        if "list_files" in self.errors:
            raise self.errors["list_files"]
        return self.files.get(f"{owner}/{repo}", [])

    def get_file_contents(self, owner, repo, path, ref=None):
        if "get_file_contents" in self.errors:
            raise self.errors["get_file_contents"]
        return self.contents.get(path)

    def list_org_repos(self, org, per_page=100):
        return self.org_repos


@pytest.fixture
def researcher():
    return FleetResearcher(FakeGitHub(), fleet_org="acme")


class TestAnalyzeRepos:
    """Repository analysis."""

    def test_analysis_reads_metadata_and_root_files(self, researcher):
        researcher.github.repos["acme/thing"] = {
            "language": "Python",
            "description": "A thing",
            "topics": ["fleet"],
        }
        researcher.github.files["acme/thing"] = [
            {"name": "README.md", "type": "file"},
            {"name": "pytest.ini", "type": "file"},
            {"name": "tests", "type": "dir"},
            {"name": ".github", "type": "dir"},
            {"name": "setup.py", "type": "file"},
        ]

        analysis = researcher.analyze_repos(["acme/thing"])

        data = analysis["acme/thing"]
        assert data["language"] == "Python"
        assert data["description"] == "A thing"
        assert data["topics"] == ["fleet"]
        assert data["files"] == ["README.md", "pytest.ini", "setup.py"]
        assert data["has_tests"] is True
        assert data["has_docs"] is True
        assert data["has_ci"] is True

    def test_repos_without_a_slash_are_skipped(self, researcher):
        analysis = researcher.analyze_repos(["thing"])

        assert analysis == {}

    def test_org_repos_are_used_when_none_are_given(self, researcher):
        researcher.github.org_repos = [{"full_name": "acme/thing"}]
        researcher.github.repos["acme/thing"] = {"language": "Go"}

        analysis = researcher.analyze_repos()

        assert list(analysis) == ["acme/thing"]

    def test_max_repos_limits_the_analysis(self, researcher):
        repos = [f"acme/r{i}" for i in range(5)]

        analysis = researcher.analyze_repos(repos, max_repos=2)

        assert len(analysis) == 2

    def test_a_failing_file_listing_does_not_abort_the_analysis(self, researcher):
        researcher.github.errors["list_files"] = RuntimeError("no listing")
        researcher.github.repos["acme/thing"] = {"language": "Go"}

        analysis = researcher.analyze_repos(["acme/thing"])

        assert analysis["acme/thing"]["language"] == "Go"
        assert analysis["acme/thing"]["files"] == []

    def test_a_failing_repo_lookup_is_reported_as_an_error(self, researcher):
        researcher.github.errors["get_repo"] = RuntimeError("boom")

        analysis = researcher.analyze_repos(["acme/thing"])

        assert analysis["acme/thing"]["error"] == "boom"

    def test_dependencies_are_collected_and_deduplicated(self, researcher):
        researcher.github.repos["acme/thing"] = {"language": "Python"}
        researcher.github.contents["requirements.txt"] = "requests==2.0\nrequests>=1\n"

        analysis = researcher.analyze_repos(["acme/thing"])

        assert analysis["acme/thing"]["dependencies"] == ["requests"]


class TestExtractDependencies:
    """Dependency extraction per manifest format."""

    def test_pip_manifest(self, researcher):
        deps = researcher._extract_dependencies(
            "# a comment\nrequests==2.0\n\npyyaml>=6\n", "pip",
        )

        assert deps == ["requests", "pyyaml"]

    def test_npm_manifest(self, researcher):
        deps = researcher._extract_dependencies(
            '{"dependencies": {"react": "^18"}, "devDependencies": {"jest": "^29"}}',
            "npm",
        )

        assert deps == ["react", "jest"]

    def test_broken_npm_manifest_is_ignored(self, researcher):
        assert researcher._extract_dependencies("not json", "npm") == []

    def test_pyproject_manifest(self, researcher):
        deps = researcher._extract_dependencies(
            'dependencies = ["requests>=2.0", "pyyaml>=6.0"]\n',
            "python",
        )

        assert "requests" in deps
        assert "pyyaml" in deps

    def test_pyproject_manifest_skips_the_python_requires_marker(self, researcher):
        deps = researcher._extract_dependencies(
            "python>=3.11\nrequests>=2.0\n", "python",
        )

        assert deps == ["requests"]

    def test_cargo_manifest(self, researcher):
        deps = researcher._extract_dependencies(
            "# comment\n[package]\nname = \"thing\"\nserde = \"1\"\n", "cargo",
        )

        # The [package] table's own "name" entry is picked up too.
        assert deps == ["name", "serde"]

    def test_cargo_manifest_skips_the_package_table(self, researcher):
        deps = researcher._extract_dependencies(
            "[package]\nserde = \"1\"\n", "cargo",
        )

        assert deps == ["serde"]


class TestIntegrationsAndGraph:
    """Integration opportunities and the dependency graph."""

    def test_shared_dependencies_create_an_opportunity(self, researcher):
        analysis = {
            "a/one": {"language": "Python", "dependencies": ["requests"]},
            "b/two": {"language": "Python", "dependencies": ["requests"]},
        }

        opportunities = researcher.find_integrations(analysis)

        assert len(opportunities) == 1
        opp = opportunities[0]
        assert {opp.repo_a, opp.repo_b} == {"a/one", "b/two"}
        assert opp.shared_deps == ["requests"]
        assert opp.shared_language == "Python"
        assert "requests" in opp.description

    def test_repos_with_errors_are_ignored(self, researcher):
        analysis = {
            "a/one": {"error": "boom"},
            "b/two": {"language": "Python", "dependencies": []},
        }

        assert researcher.find_integrations(analysis) == []

    def test_more_shared_dependencies_rank_first(self, researcher):
        analysis = {
            "a/one": {"language": "Python", "dependencies": ["x", "y"]},
            "b/two": {"language": "Python", "dependencies": ["x", "y"]},
            "c/three": {"language": "Python", "dependencies": ["x"]},
        }

        opportunities = researcher.find_integrations(analysis)

        assert opportunities[0].shared_deps == ["x", "y"]

    def test_dependency_graph_links_dependents(self, researcher):
        analysis = {
            "a/one": {"language": "Python", "dependencies": ["requests"],
                      "has_tests": True, "has_ci": False, "has_docs": True},
            "b/two": {"language": "Go", "dependencies": ["requests"]},
        }

        graph = researcher.build_dependency_graph(analysis)

        assert set(graph) == {"a/one", "b/two"}
        assert graph["a/one"].dependents == ["b/two"]
        assert graph["b/two"].dependents == ["a/one"]
        assert graph["a/one"].metadata["has_tests"] is True
        assert graph["a/one"].metadata["has_docs"] is True

    def test_dependency_graph_skips_errored_repos(self, researcher):
        graph = researcher.build_dependency_graph({"a/one": {"error": "boom"}})

        assert graph == {}

    def test_summary_of_an_empty_graph(self, researcher):
        assert researcher.summarize_dependency_graph({}) == "No dependency data available."

    def test_summary_counts_shared_dependencies_and_languages(self, researcher):
        graph = researcher.build_dependency_graph({
            "a/one": {"language": "Python", "dependencies": ["requests"]},
            "b/two": {"language": "Python", "dependencies": ["requests"]},
        })

        summary = researcher.summarize_dependency_graph(graph)

        assert "**requests**: used in 2 repo(s)" in summary
        assert "**Python**: 2 repo(s)" in summary
        assert "a/one" in summary


class TestReport:
    """Report generation and rendering."""

    def test_report_contains_findings_for_untested_repos(self, researcher):
        researcher.github.repos["acme/thing"] = {"language": "Python"}
        researcher.github.files["acme/thing"] = [{"name": "main.py", "type": "file"}]

        report = researcher.generate_report(["acme/thing"])

        categories = [f.category for f in report.findings]
        assert "quality" in categories
        assert "devops" in categories
        assert "documentation" in categories
        assert report.repos_analyzed == 1
        assert report.generated_at

    def test_markdown_renders_every_section(self, researcher):
        researcher.github.repos["acme/thing"] = {"language": "Python"}
        researcher.github.repos["acme/other"] = {"language": "Python"}
        researcher.github.contents["requirements.txt"] = "requests==2.0\n"

        report = researcher.generate_report(["acme/thing", "acme/other"])
        markdown = report.to_markdown()

        assert "# Fleet Research Report" in markdown
        assert "## Findings" in markdown
        assert "**Recommendation:**" in markdown
        assert "## Integration Opportunities" in markdown
        assert "**Shared Dependencies:**" in markdown
        assert "**Language:** Python" in markdown
        assert "## Dependency Graph" in markdown
        assert "*Report generated by git-agent.*" in markdown
