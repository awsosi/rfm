"""Image rules, only-photos mode, folder replace

- ``image_rule_configs``: versions of the metadata-only photo rules. Version 1
  is seeded with the built-in defaults (api/services/image_rules/defaults.py).
- ``image_tags_seen``: metadata tags met in photos, for the rule form.
- ``image_validation_runs``: results per folder, linked to the operation.
- ``operationtype`` gains ``REPLACE``.
- ``push_only_photos`` (on): PUSH copies only photos whose names match the
  file name rules; other files and subfolders stay in the source folder.
- ``image_rules_enabled`` and ``replace_*`` config.

Only missing config rows are inserted: a value an operator set is kept.

Like 012-023 this is its own revision, because 001 is already applied on live
databases.

Revision ID: 024
Revises: 023
"""
import json
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from api.services.image_rules.defaults import default_config

revision: str = '024'
down_revision: Union[str, None] = '023'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# (key, value, config_type, description)
_CONFIG_SEED = [
    ('push_only_photos', 'true', 'BOOLEAN',
     'PUSH copies only photos whose names match the file name rules; other files and subfolders stay in the source'),
    ('image_rules_enabled', 'true', 'BOOLEAN',
     'Check photo metadata against the image rules before PUSH and folder replace (needs a worker with the read_headers command)'),
    ('replace_enabled', 'true', 'BOOLEAN', 'Folder replace (Podmiana zawartości folderu)'),
    ('replace_allowed_roles', json.dumps(["MANAGER", "ADMIN"]), 'JSON',
     'Roles that may replace folder contents'),
    ('replace_account_overrides', '{}', 'JSON',
     'Per account, stronger than the role: {"username": "allow" or "deny"}'),
    ('replace_backup_path', 'B:/_backup', 'STRING',
     'Where replaced contents are kept; must be inside Path B (same share), so moving there is a rename'),
    ('replace_backup_retention_days', '30', 'INT',
     'Days before a replace backup is deleted for good; 0 keeps backups forever'),
    ('replace_search_depth', '1', 'INT',
     'How many folder levels of Path B are searched for the catalog (1 = directly inside)'),
]


def upgrade() -> None:
    # Allowed inside the migration transaction on PostgreSQL 12+, as long as
    # the new value is not used in the same transaction.
    op.execute("ALTER TYPE operationtype ADD VALUE IF NOT EXISTS 'REPLACE'")

    configs = op.create_table(
        'image_rule_configs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('config', sa.JSON(), nullable=False),
        sa.Column('diff', sa.JSON(), nullable=False),
        sa.Column('comment', sa.Text(), nullable=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('username', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        'image_tags_seen',
        sa.Column('tag', sa.String(200), primary_key=True),
        sa.Column('example', sa.Text(), nullable=True),
        sa.Column('last_seen', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_table(
        'image_validation_runs',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('username', sa.Text(), nullable=True),
        sa.Column('operation_id', sa.Integer(), sa.ForeignKey('operations.id', ondelete='CASCADE'), nullable=True),
        sa.Column('scope', sa.String(16), nullable=False),
        sa.Column('path', sa.Text(), nullable=False),
        sa.Column('config_version', sa.Integer(), nullable=True),
        sa.Column('status', sa.String(16), nullable=False),
        sa.Column('results', sa.JSON(), nullable=False),
        sa.Column('file_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('duration_ms', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('warnings_accepted', sa.Boolean(), nullable=False, server_default='false'),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_image_validation_runs_operation_id', 'image_validation_runs', ['operation_id'])
    op.create_index('ix_image_validation_runs_created_at', 'image_validation_runs', ['created_at'])

    op.bulk_insert(configs, [{"config": default_config(), "diff": [], "comment": "Wartości domyślne"}])

    conn = op.get_bind()
    for key, value, config_type, description in _CONFIG_SEED:
        conn.execute(
            sa.text(
                "INSERT INTO config (key, value, type, description) "
                "VALUES (:key, :value, CAST(:type AS configtype), :description) "
                "ON CONFLICT (key) DO NOTHING"
            ),
            {"key": key, "value": value, "type": config_type, "description": description},
        )


def downgrade() -> None:
    conn = op.get_bind()
    conn.execute(
        sa.text("DELETE FROM config WHERE key = ANY(:keys)"),
        {"keys": [key for key, *_ in _CONFIG_SEED]},
    )
    op.drop_table('image_validation_runs')
    op.drop_table('image_tags_seen')
    op.drop_table('image_rule_configs')
    # PostgreSQL cannot drop an enum value, and code before 024 cannot load it:
    # keep the history entries as UPDATE, the closest older type
    conn.execute(sa.text("UPDATE operations SET type = 'UPDATE' WHERE type::text = 'REPLACE'"))
