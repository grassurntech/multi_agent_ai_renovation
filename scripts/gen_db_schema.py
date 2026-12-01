"""Regenerate docs/generated/db-schema.md from the SQLAlchemy models."""

from pathlib import Path

import reno_agents.db.models  # noqa: F401  (registers tables on Base.metadata)
from reno_agents.db.base import Base
from reno_agents.db.schema_doc import render_schema_markdown

OUT = Path(__file__).resolve().parents[1] / "docs" / "generated" / "db-schema.md"


def main() -> None:
    OUT.write_text(render_schema_markdown(Base.metadata), encoding="utf-8")
    print(f"wrote {OUT}")


if __name__ == "__main__":
    main()
