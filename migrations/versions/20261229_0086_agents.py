"""Agenten: Aufträge, Läufe und Vorschläge (ADR-017).

Revision ID: 20261229_0086
Revises: 20261229_0084
Create Date: 2026-12-29
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "20261229_0086"
down_revision = "20261229_0084"
branch_labels = None
depends_on = None


def _reference(name: str, target: str, ondelete: str, *, nullable: bool = False) -> sa.Column:
    return sa.Column(
        name, sa.Integer(), sa.ForeignKey(f"{target}.id", ondelete=ondelete), nullable=nullable
    )


def upgrade() -> None:
    op.create_table(
        "agent",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        sa.Column("template_key", sa.String(40), nullable=True),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("description", sa.String(300), nullable=False),
        sa.Column("instructions", sa.Text(), nullable=False),
        sa.Column("tool_groups", sa.JSON(), nullable=False),
        sa.Column("allow_proposals", sa.Boolean(), nullable=False),
        sa.Column("schedule", sa.String(10), nullable=False),
        sa.Column("schedule_weekday", sa.Integer(), nullable=True),
        sa.Column("schedule_day", sa.Integer(), nullable=True),
        sa.Column("schedule_time", sa.String(5), nullable=True),
        _reference("schedule_user_id", "user", "SET NULL", nullable=True),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "schedule IN ('none', 'daily', 'weekly', 'monthly')", name="ck_agent_schedule"
        ),
        sa.UniqueConstraint("company_id", "template_key", name="uq_agent_company_template"),
    )
    op.create_index("ix_agent_next_run_at", "agent", ["next_run_at"])

    op.create_table(
        "agent_run",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("agent_id", "agent", "CASCADE"),
        sa.Column("agent_name", sa.String(80), nullable=False),
        sa.Column("trigger", sa.String(10), nullable=False),
        sa.Column("status", sa.String(10), nullable=False),
        _reference("user_id", "user", "SET NULL", nullable=True),
        sa.Column("started_by", sa.String(120), nullable=False),
        sa.Column("progress", sa.String(200), nullable=True),
        sa.Column("report", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("tool_calls", sa.JSON(), nullable=True),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('running', 'done', 'failed', 'cancelled')", name="ck_agent_run_status"
        ),
        sa.CheckConstraint("trigger IN ('manual', 'schedule')", name="ck_agent_run_trigger"),
    )
    op.create_index("ix_agent_run_company", "agent_run", ["company_id", "id"])
    op.create_index(
        "uq_agent_run_running",
        "agent_run",
        ["agent_id"],
        unique=True,
        postgresql_where=sa.text("status = 'running'"),
        sqlite_where=sa.text("status = 'running'"),
    )

    op.create_table(
        "agent_proposal",
        sa.Column("id", sa.Integer(), primary_key=True),
        _reference("tenant_id", "tenant", "CASCADE"),
        _reference("company_id", "company", "CASCADE"),
        _reference("agent_id", "agent", "CASCADE"),
        _reference("run_id", "agent_run", "CASCADE"),
        sa.Column("tool_name", sa.String(80), nullable=False),
        sa.Column("arguments", sa.JSON(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("status", sa.String(12), nullable=False),
        sa.Column("result_text", sa.Text(), nullable=True),
        sa.Column("decided_by", sa.String(120), nullable=True),
        sa.Column("decided_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "status IN ('open', 'executing', 'done', 'failed', 'rejected', 'superseded')",
            name="ck_agent_proposal_status",
        ),
    )
    op.create_index("ix_agent_proposal_run", "agent_proposal", ["run_id"])
    op.create_index(
        "ix_agent_proposal_company_status", "agent_proposal", ["company_id", "status"]
    )
    op.create_index("ix_agent_proposal_agent_status", "agent_proposal", ["agent_id", "status"])


def downgrade() -> None:
    op.drop_table("agent_proposal")
    op.drop_table("agent_run")
    op.drop_table("agent")
