"""A unit's dates (user testing batch 4): ready to lease, move-in and leased.

``units`` gains ``ready_by``, the date we aim to hand the unit to leasing; ``move_in_on``, the
tenant's date; and ``leased_on``, set when leasing marks a ready unit leased. All are optional.
Downgrade drops them and what they hold.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_COLUMNS = ("ready_by", "move_in_on", "leased_on")


def upgrade() -> None:
    with op.batch_alter_table("units", schema=None) as batch_op:
        for name in _COLUMNS:
            batch_op.add_column(sa.Column(name, sa.Date(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("units", schema=None) as batch_op:
        for name in reversed(_COLUMNS):
            batch_op.drop_column(name)
