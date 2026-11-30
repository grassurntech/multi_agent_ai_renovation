"""Media intake, storage, video handling and the model media adapter.

``MediaRejected`` lives here (re-exported by ``intake``) so ``video`` can raise it without an
import cycle between ``intake`` and ``video``.
"""

from typing import Final

MB: Final = 1024 * 1024


class MediaRejected(Exception):
    """A file that will not be stored; ``reason`` says why in plain words."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


__all__ = ["MB", "MediaRejected"]
