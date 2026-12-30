"""Rétractation, arrêt avec remboursement et rappel de renouvellement annuel

Revision ID: d2b7e5c8a410
Revises: c9f1a4b7e362
Create Date: 2026-12-30 20:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = 'd2b7e5c8a410'
down_revision = 'c9f1a4b7e362'
branch_labels = None
depends_on = None


def upgrade():
    # Nouvelle table et ADD COLUMN seulement : aucune table existante n'est reconstruite.
    op.add_column('users', sa.Column('subscribed_at', sa.DateTime(timezone=True), nullable=True))
    op.add_column('users', sa.Column('renewal_notice_for', sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        'subscription_endings',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=True),
        sa.Column('reason', sa.String(length=20), nullable=False),
        sa.Column('refund', sa.Boolean(), nullable=False),
        sa.Column('stripe_customer_id', sa.String(length=64), nullable=False),
        sa.Column('stripe_subscription_id', sa.String(length=64), nullable=True),
        sa.Column('requested_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('done_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('amount', sa.Integer(), nullable=True),
        sa.Column('currency', sa.String(length=3), nullable=True),
        sa.Column('error', sa.String(length=255), nullable=True),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_subscription_endings_user_id', 'subscription_endings', ['user_id'])


def downgrade():
    op.drop_table('subscription_endings')
    op.drop_column('users', 'renewal_notice_for')
    op.drop_column('users', 'subscribed_at')
