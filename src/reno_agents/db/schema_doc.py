"""Render the SQLAlchemy metadata as the generated schema doc."""

from sqlalchemy import MetaData, UniqueConstraint

HEADER = """# Database Schema (generated)

> Generated file — do not hand-edit. Regenerate from the schema source after migrations:
> `uv run python scripts/gen_db_schema.py`
"""


def render_schema_markdown(metadata: MetaData) -> str:
    """Deterministic markdown: tables sorted by name, columns in definition order."""
    parts = [HEADER]
    for name in sorted(metadata.tables):
        table = metadata.tables[name]
        lines = [f"## `{name}`", "", "| Column | Type | Nullable | FK |", "|---|---|---|---|"]
        for col in table.columns:
            fks = ", ".join(f"`{fk.target_fullname}`" for fk in sorted(col.foreign_keys, key=str))
            pk = " (PK)" if col.primary_key else ""
            lines.append(
                f"| `{col.name}`{pk} | `{col.type!r}` | {'yes' if col.nullable else 'no'} | {fks} |"
            )
        uniques = {
            ", ".join(c.name for c in con.columns)
            for con in table.constraints
            if isinstance(con, UniqueConstraint)
        } | {col.name for col in table.columns if col.unique}
        for ix in table.indexes:
            if ix.unique:
                where = ix.dialect_options["postgresql"].get("where")
                cols = ", ".join(c.name for c in ix.columns)
                uniques.add(f"{cols}) where ({where}" if where is not None else cols)
        if uniques:
            lines += ["", "Unique: " + "; ".join(f"({u})" for u in sorted(uniques))]
        parts.append("\n".join(lines) + "\n")
    return "\n".join(parts)
