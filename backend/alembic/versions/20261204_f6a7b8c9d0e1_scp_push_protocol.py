"""firmware push: SCP_PUSH transfer protocol (app copies the image onto the device)

Revision ID: f6a7b8c9d0e1
Revises: e5f6a7b8c9d0
Create Date: 2026-12-04

Idempotent (see app.database.migrate_to_head). SQLite stores the enum as
plain text, so only PostgreSQL's native enum type needs the new member.
"""

from __future__ import annotations

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f6a7b8c9d0e1"
down_revision: Union[str, None] = "e5f6a7b8c9d0"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute(sa.text("ALTER TYPE transferprotocol ADD VALUE IF NOT EXISTS 'SCP_PUSH'"))


def downgrade() -> None:
    # PostgreSQL can't drop an enum member; leaving it is harmless.
    pass
