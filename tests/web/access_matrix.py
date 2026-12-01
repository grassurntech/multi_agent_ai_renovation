"""Shared pieces of the route x role access matrix (see ``test_access_matrix.py``).

Screen tasks add ``tests/web/access_rows_<area>.py`` with ``ROWS: list[Row]``, importing
``Row``, ``World``, ``PUBLIC`` and ``ANY_USER`` from here.
"""

import importlib.util
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy.orm import Session, sessionmaker

from reno_agents.db.models import User

PUBLIC = "public"  # no sign-in needed
ANY_USER = "any signed-in user"


@dataclass(frozen=True)
class World:
    """Objects every row can use. ``params`` hooks may add more through ``factory``."""

    factory: sessionmaker[Session]
    unit_id: str


@dataclass(frozen=True)
class Row:
    method: str
    path: str  # the route's path template, e.g. "/units/{unit_id}"
    allowed: frozenset[str] | str  # role names, ANY_USER or PUBLIC
    ok: frozenset[int] = frozenset({200, 303})
    data: Mapping[str, str] = field(default_factory=dict)
    params: Callable[[World, User | None], Mapping[str, str]] | None = None

    @property
    def key(self) -> tuple[str, str]:
        return self.method, self.path


def collect_rows() -> list[Row]:
    """Every ``ROWS`` from ``tests/web/access_rows_*.py``, in file-name order."""
    rows: list[Row] = []
    for path in sorted(Path(__file__).parent.glob("access_rows_*.py")):
        spec = importlib.util.spec_from_file_location(f"_matrix_{path.stem}", path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        rows.extend(module.ROWS)
    return rows
