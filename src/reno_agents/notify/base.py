"""The ``Notifier`` interface and its two Phase 2 implementations."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

log = logging.getLogger(__name__)


class Notifier(Protocol):
    def send(self, to: Sequence[str], subject: str, body: str) -> None: ...


@dataclass(frozen=True)
class SentMessage:
    to: tuple[str, ...]
    subject: str
    body: str


@dataclass
class MemoryNotifier:
    """Keeps every message in ``sent``. For tests and dry runs."""

    sent: list[SentMessage] = field(default_factory=list)

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        self.sent.append(SentMessage(tuple(to), subject, body))


class LogNotifier:
    """Logs the subject and recipient count. Never the body or the addresses."""

    def send(self, to: Sequence[str], subject: str, body: str) -> None:
        log.info("notification: subject=%r recipients=%d", subject, len(to))
