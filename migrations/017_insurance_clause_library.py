"""017: Add insurance clause library extension tables.

Stores private domain-extension import jobs, review drafts, and committed
insurance clause atoms. Layered on top of the AgentD public head
(015 -> 016_sessions_is_internal -> 017_insurance_clause_library) so that
clause-import sessions can mark themselves as is_internal=true and stay out
of the ordinary user session list.
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "017"
down_revision = "016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "insurance_clause_import_jobs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default="uploaded"),
        sa.Column("upload_root", sa.Text(), nullable=False, server_default=""),
        sa.Column("artifact_root", sa.Text(), nullable=False, server_default=""),
        sa.Column("import_session_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("agent_run_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("current_phase", sa.Text(), nullable=False, server_default=""),
        sa.Column("summary", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
    )

    op.create_table(
        "insurance_clauses",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("clause_type", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash_exact", sa.Text(), nullable=False),
        sa.Column("content_hash_normalized", sa.Text(), nullable=False),
        sa.Column("applicable_main_clauses", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("source_ref", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("imported_from_job_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("imported_from_item_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("clause_type in ('main', 'additional')", name="ck_insurance_clauses_type"),
        sa.CheckConstraint("length(trim(name)) > 0", name="ck_insurance_clauses_name_nonempty"),
        sa.CheckConstraint("length(trim(content)) > 0", name="ck_insurance_clauses_content_nonempty"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["imported_from_job_id"], ["insurance_clause_import_jobs.id"], ondelete="SET NULL"),
    )

    op.create_table(
        "insurance_clause_import_items",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("job_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("clause_type", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("normalized_name", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("content_hash_exact", sa.Text(), nullable=False),
        sa.Column("content_hash_normalized", sa.Text(), nullable=False),
        sa.Column("applicable_main_clauses", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("tags", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("source_ref", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("metadata_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("validation_status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("review_status", sa.Text(), nullable=False, server_default="pending"),
        sa.Column("duplicate_name_clause_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("duplicate_content_clause_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("warnings", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("errors", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("clause_type in ('main', 'additional')", name="ck_insurance_clause_import_items_type"),
        sa.ForeignKeyConstraint(["job_id"], ["insurance_clause_import_jobs.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["duplicate_name_clause_id"], ["insurance_clauses.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["duplicate_content_clause_id"], ["insurance_clauses.id"], ondelete="SET NULL"),
    )

    op.create_index("idx_insurance_clauses_type_name", "insurance_clauses", ["clause_type", "category", "normalized_name"])
    op.create_index("idx_insurance_clauses_normalized_name", "insurance_clauses", ["normalized_name"])
    op.create_index("idx_insurance_clauses_category", "insurance_clauses", ["category"])
    op.create_index("idx_insurance_clauses_active", "insurance_clauses", ["is_active"])
    op.create_index("idx_insurance_clauses_content_hash_normalized", "insurance_clauses", ["content_hash_normalized"])
    op.create_index("idx_insurance_clause_import_items_job", "insurance_clause_import_items", ["job_id", "ordinal"])


def downgrade() -> None:
    op.drop_index("idx_insurance_clause_import_items_job", table_name="insurance_clause_import_items")
    op.drop_index("idx_insurance_clauses_content_hash_normalized", table_name="insurance_clauses")
    op.drop_index("idx_insurance_clauses_active", table_name="insurance_clauses")
    op.drop_index("idx_insurance_clauses_category", table_name="insurance_clauses")
    op.drop_index("idx_insurance_clauses_normalized_name", table_name="insurance_clauses")
    op.drop_index("idx_insurance_clauses_type_name", table_name="insurance_clauses")
    op.drop_table("insurance_clause_import_items")
    op.drop_table("insurance_clauses")
    op.drop_table("insurance_clause_import_jobs")
