"""grab_attempt.client_instance

Revision ID: 5b8e1c2d7f30
Revises: 12c394282762
Create Date: 2026-12-10
"""

from __future__ import annotations

from alembic import op

revision = "5b8e1c2d7f30"
down_revision = "12c394282762"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The torrent client is no longer always Deluge (qBittorrent became a client type in
    # 0.12.0); the column keeps its values, the instance names from policy.torrents.
    with op.batch_alter_table("grab_attempt") as batch_op:
        batch_op.alter_column("deluge_instance", new_column_name="client_instance")


def downgrade() -> None:
    with op.batch_alter_table("grab_attempt") as batch_op:
        batch_op.alter_column("client_instance", new_column_name="deluge_instance")
