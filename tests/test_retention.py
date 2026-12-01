from datetime import datetime, timedelta, timezone

import pytest

from agent_message_bus.database import MessageRepository, NotFound
from agent_message_bus.retention import RetentionPolicy, cleanup


def test_retention_has_safe_minimums():
    assert RetentionPolicy(0, -1).safe() == RetentionPolicy(1, 1)


def test_configured_retention_days_have_one_day_minimum(monkeypatch):
    pytest.importorskip("fcntl", reason="Bus configuration API imports the POSIX file repository")
    from agent_message_bus.api import policy_from_env

    monkeypatch.setenv("ACK_RETENTION_DAYS", "0")
    monkeypatch.setenv("REJECT_RETENTION_DAYS", "-5")
    assert policy_from_env() == RetentionPolicy(1, 1)


@pytest.mark.parametrize(("status", "retention_days"), [("acknowledged", 7), ("rejected", 11)])
def test_cleanup_respects_configured_terminal_cutoff(tmp_path, monkeypatch, status, retention_days):
    policy = RetentionPolicy(acknowledged_days=7, rejected_days=11)
    repo = MessageRepository(tmp_path / "bus.sqlite3")
    now = datetime(2026, 1, 15, 12, tzinfo=timezone.utc)
    cutoff = now - timedelta(days=retention_days)
    clock = cutoff
    monkeypatch.setattr("agent_message_bus.database.now_utc", lambda: clock)
    messages = []
    for offset in (-1, 0, 1):
        clock = cutoff + timedelta(seconds=offset)
        message = repo.insert(sender="hermes", recipient="codex", message_type="fixture", body={})
        repo.claim(message.id, "codex")
        if status == "acknowledged":
            repo.acknowledge(message.id, "codex")
        else:
            repo.reject(message.id, "codex", "Fixture declined")
        messages.append(message.id)

    clock = now
    assert cleanup(repo, policy) == {
        "acknowledged_deleted": int(status == "acknowledged"),
        "rejected_deleted": int(status == "rejected"),
    }
    outside, at_cutoff, inside = messages
    with pytest.raises(NotFound):
        repo.get(outside)
    assert repo.get(at_cutoff).status == status
    assert repo.get(inside).status == status
