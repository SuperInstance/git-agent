"""Tests for FleetCommunicator -- bottles and inter-agent messages.

Covers reading bottles (including the timestamp filter), sending bottles and
I2I messages, and reading back the I2I messages that were addressed to this
agent.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from git_agent.fleet.communicator import FleetCommunicator, I2IMessage

NL = chr(10)


class FakeGitHub:
    """Records what is written and serves canned directory listings."""

    def __init__(self, files=None, contents=None, error=None):
        self.files = files or []
        self.contents = contents or {}
        self.error = error
        self.writes = []

    def create_or_update_file(self, owner, repo, path, content, message, branch, sha=None):
        self.writes.append({
            "owner": owner, "repo": repo, "path": path,
            "content": content, "message": message, "branch": branch,
        })
        return {"content": {"sha": "abc123"}}

    def get_bottles(self, owner, repo):
        return self.contents.get("bottles", [])

    def list_files(self, owner, repo, path="", ref=None):
        if self.error is not None:
            raise self.error
        return self.files

    def get_file_contents(self, owner, repo, path, ref=None):
        return self.contents.get(path)


@pytest.fixture
def communicator():
    return FleetCommunicator(FakeGitHub(), fleet_org="acme", agent_name="Super Z")


class TestReadBottles:
    """Reading bottles back from the fleet."""

    def test_bottle_fields_are_parsed(self, communicator):
        communicator.github.contents["bottles"] = [{
            "title": "greeting",
            "content": (
                "**From:** Agent A" + NL
                + "**Time:** 2025-01-01T00:00:00Z" + NL
                + "**Stage:** pilot" + NL
                + "**To:** Agent B" + NL
                + NL
                + "the body"
            ),
            "path": "message-in-a-bottle/greeting.md",
        }]

        bottles = communicator.read_bottles()

        assert len(bottles) == 1
        bottle = bottles[0]
        assert bottle.sender == "Agent A"
        assert bottle.timestamp == "2025-01-01T00:00:00Z"
        assert bottle.stage == "pilot"
        assert bottle.target == "Agent B"
        assert bottle.title == "greeting"

    def test_bottles_before_the_since_marker_are_skipped(self, communicator):
        communicator.github.contents["bottles"] = [
            {
                "title": "old",
                "content": "**From:** A" + NL + "**Time:** 2025-01-01T00:00:00Z" + NL,
            },
            {
                "title": "new",
                "content": "**From:** A" + NL + "**Time:** 2025-06-01T00:00:00Z" + NL,
            },
        ]

        bottles = communicator.read_bottles(since="2025-03-01T00:00:00Z")

        assert [b.title for b in bottles] == ["new"]

    def test_an_unparsable_timestamp_does_not_drop_the_bottle(self, communicator):
        communicator.github.contents["bottles"] = [
            {"title": "odd", "content": "**From:** A" + NL + "**Time:** not-a-date" + NL},
        ]

        bottles = communicator.read_bottles(since="2025-03-01T00:00:00Z")

        assert [b.title for b in bottles] == ["odd"]

    def test_reading_from_a_named_repo(self, communicator):
        assert communicator.read_bottles("other-repo") == []


class TestSendMessages:
    """Sending bottles and I2I messages."""

    def test_push_bottle_writes_the_formatted_bottle(self, communicator):
        result = communicator.push_bottle("hello", title="greeting", stage="pilot")

        write = communicator.github.writes[0]
        assert write["path"] == "message-in-a-bottle/greeting.md"
        assert write["message"] == "Add bottle: greeting"
        assert write["branch"] == "main"
        assert "**From:** Super Z" in write["content"]
        assert "**Stage:** pilot" in write["content"]
        assert "hello" in write["content"]
        assert result["status"] == "created"
        assert result["path"] == "message-in-a-bottle/greeting.md"

    def test_push_bottle_generates_a_title(self, communicator):
        result = communicator.push_bottle("hello")

        assert result["title"].startswith("bottle-")
        assert result["path"] == f"message-in-a-bottle/{result['title']}.md"

    def test_broadcast_status_includes_the_current_task(self, communicator):
        communicator.broadcast_status(stage="pilot", tasks_completed=2, tasks_failed=1,
                                     current_task="T5", notes="all good")

        content = communicator.github.writes[0]["content"]
        assert "**Stage:** pilot" in content
        assert "**Tasks Completed:** 2" in content
        assert "**Tasks Failed:** 1" in content
        assert "**Current Task:** T5" in content
        assert "all good" in content

    def test_broadcast_status_without_a_task_or_notes(self, communicator):
        communicator.broadcast_status(stage="seed")

        content = communicator.github.writes[0]["content"]
        assert "**Current Task:**" not in content
        assert "all good" not in content

    def test_send_i2i_message_writes_the_message(self, communicator):
        result = communicator.send_i2i_message(
            "Agent B", "Coordination needed", "please help",
            priority="high", task_refs=["T1", "T2"], requires_response=True,
        )

        write = communicator.github.writes[0]
        assert write["path"].startswith("i2i-messages/Super Z-to-Agent B-")
        assert write["path"].endswith(".md")
        assert write["message"] == "I2I: Coordination needed"
        assert "recipient: Agent B" in write["content"]
        assert "priority: high" in write["content"]
        assert "requires_response: true" in write["content"]
        assert "task_refs: T1, T2" in write["content"]
        assert result["status"] == "sent"


class TestReadI2IMessages:
    """Reading inter-agent messages."""

    def test_messages_are_parsed_and_sorted(self, communicator):
        older = (
            "---" + NL + "sender: A" + NL + "recipient: B" + NL
            + "subject: older" + NL + "timestamp: 2025-01-01T00:00:00" + NL
            + "---" + NL + NL + "old body"
        )
        newer = (
            "---" + NL + "sender: A" + NL + "recipient: B" + NL
            + "subject: newer" + NL + "timestamp: 2025-05-01T00:00:00" + NL
            + "---" + NL + NL + "new body"
        )
        communicator.github.files = [
            {"type": "file", "name": "old.md"},
            {"type": "file", "name": "new.md"},
            {"type": "file", "name": "notes.txt"},
            {"type": "dir", "name": "sub"},
        ]
        communicator.github.contents["i2i-messages/old.md"] = older
        communicator.github.contents["i2i-messages/new.md"] = newer

        messages = communicator.read_i2i_messages()

        assert [m.subject for m in messages] == ["newer", "older"]
        assert messages[0].body == "new body"

    def test_messages_for_another_agent_are_filtered_out(self, communicator):
        content = (
            "---" + NL + "sender: A" + NL + "recipient: C" + NL
            + "subject: theirs" + NL + "timestamp: 2025-05-01T00:00:00" + NL
            + "---" + NL + NL + "body"
        )
        communicator.github.files = [{"type": "file", "name": "m.md"}]
        communicator.github.contents["i2i-messages/m.md"] = content

        assert communicator.read_i2i_messages("B") == []

    def test_unparsable_and_empty_files_are_skipped(self, communicator):
        communicator.github.files = [{"type": "file", "name": "a.md"}]
        communicator.github.contents["i2i-messages/a.md"] = "no front matter here"

        assert communicator.read_i2i_messages() == []

    def test_a_listing_failure_returns_no_messages(self, communicator):
        communicator.github.error = RuntimeError("api down")

        assert communicator.read_i2i_messages() == []


class TestI2IMessageFormat:
    """The I2I message format itself."""

    def test_parse_extracts_the_front_matter(self):
        content = (
            "---" + NL + "sender: A" + NL + "recipient: B" + NL
            + "subject: S" + NL + "timestamp: 2025-01-01T00:00:00" + NL
            + "priority: urgent" + NL + "requires_response: true" + NL
            + "task_refs: T1, T2" + NL + "---" + NL + NL + "the body"
        )

        msg = I2IMessage.parse(content)

        assert msg is not None
        assert msg.sender == "A"
        assert msg.recipient == "B"
        assert msg.subject == "S"
        assert msg.priority == "urgent"
        assert msg.requires_response is True
        assert msg.task_refs == ["T1", "T2"]
        assert msg.body == "the body"

    def test_parse_of_a_message_without_front_matter(self):
        assert I2IMessage.parse("just text") is None
