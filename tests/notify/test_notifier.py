"""Notifier interface: an in-memory sink for tests and a log sink that never leaks content."""

import logging

import pytest

from reno_agents.notify.base import LogNotifier, MemoryNotifier, Notifier


def test_memory_notifier_records_each_send() -> None:
    n = MemoryNotifier()
    n.send(["pm@example.com"], "Subject A", "Body A")
    n.send(["am@example.com", "pm@example.com"], "Subject B", "Body B")
    assert [(m.to, m.subject, m.body) for m in n.sent] == [
        (("pm@example.com",), "Subject A", "Body A"),
        (("am@example.com", "pm@example.com"), "Subject B", "Body B"),
    ]


def test_memory_notifier_copies_recipients() -> None:
    n = MemoryNotifier()
    to = ["pm@example.com"]
    n.send(to, "s", "b")
    to.append("other@example.com")
    assert n.sent[0].to == ("pm@example.com",)


def test_log_notifier_logs_subject_and_count_only(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="reno_agents.notify")
    LogNotifier().send(["a@example.com", "b@example.com"], "[Reno] U-1: slip", "secret body")
    text = caplog.text
    assert "[Reno] U-1: slip" in text
    assert "2" in text
    assert "secret body" not in text
    assert "example.com" not in text


def test_both_implementations_satisfy_protocol() -> None:
    notifiers: list[Notifier] = [MemoryNotifier(), LogNotifier()]
    for n in notifiers:
        n.send([], "s", "b")
