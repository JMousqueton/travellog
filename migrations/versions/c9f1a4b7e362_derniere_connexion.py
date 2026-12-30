"""Date de dernière connexion des utilisateurs

Revision ID: c9f1a4b7e362
Revises: a7c3e9d1f254
Create Date: 2026-12-30 09:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'c9f1a4b7e362'
down_revision = 'a7c3e9d1f254'
branch_labels = None
depends_on = None


def upgrade():
    # ADD COLUMN seulement : la table n'est pas reconstruite.
    op.add_column('users', sa.Column('last_login_at', sa.DateTime(timezone=True), nullable=True))


def downgrade():
    op.drop_column('users', 'last_login_at')
