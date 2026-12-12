"""Evaluation-only simulator request log (ADR 0013 section 5).

The simulator appends one row per request it receives, and only when the
evaluation harness turns the log on. The simulator role may insert but not
read, change or delete rows; the oracle role may only read them. Runtime roles
have no access.

Revision ID: 20261207_0015
Revises: 20261112_0014
Create Date: 2026-12-07
"""

from collections.abc import Sequence

from alembic import op

revision: str = "20261207_0015"
down_revision: str | None = "20261112_0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


ORACLE_TABLES = ", ".join(
    f"app.{table}"
    for table in (
        "combined_half",
        "combined_reply",
        "incident_handoff",
        "incident_report",
        "subscription_choice",
    )
)


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE simulator.request_log (
          id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
          received_at timestamptz NOT NULL,
          completed_at timestamptz NOT NULL,
          method text NOT NULL,
          path text NOT NULL,
          request_kind text NOT NULL,
          account_id uuid,
          action_type text,
          action_id text,
          effect_key text,
          status_code integer NOT NULL,
          error_code text,
          request_id text,
          test_fault text,
          dispatch_origin jsonb,
          CONSTRAINT request_log_kind CHECK (
            request_kind IN ('create', 'operation_query', 'read', 'other')
          ),
          CONSTRAINT request_log_action_type CHECK (
            action_type IS NULL OR action_type IN ('refund', 'cancel_at_period_end')
          ),
          CONSTRAINT request_log_create_identity CHECK (
            request_kind <> 'create' OR action_type IS NOT NULL
          ),
          CONSTRAINT request_log_order CHECK (completed_at >= received_at)
        )
        """
    )
    op.execute("CREATE INDEX request_log_effect_key ON simulator.request_log (effect_key)")
    op.execute("CREATE INDEX request_log_action_id ON simulator.request_log (action_id)")
    op.execute("GRANT INSERT ON TABLE simulator.request_log TO resolveai_simulator")
    op.execute("GRANT SELECT ON TABLE simulator.request_log TO resolveai_oracle")
    # Later tables the oracle reads (ADR 0013 section 6 fields); rows stay tenant-scoped.
    op.execute(f"GRANT SELECT ON TABLE {ORACLE_TABLES} TO resolveai_oracle")


def downgrade() -> None:
    op.execute(f"REVOKE SELECT ON TABLE {ORACLE_TABLES} FROM resolveai_oracle")
    op.execute("DROP TABLE simulator.request_log")
