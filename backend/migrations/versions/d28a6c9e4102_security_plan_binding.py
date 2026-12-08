"""Bind approvals to immutable plans; persist conversation security provenance."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "d28a6c9e4102"
down_revision = "7e2a9c4d1b60"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("approvals", sa.Column("plan_digest", sa.String(64), nullable=True))
    op.add_column("chat_threads", sa.Column("security_flags", postgresql.JSONB(), nullable=True))
    op.add_column("messages", sa.Column("security_flags", postgresql.JSONB(), nullable=True))
    op.execute("""UPDATE chat_threads t SET security_flags =
      '[{"tool":"history","status":"unscanned","signals":["legacy_history"],"reason":"Historical context predates security scanning; start a fresh diagnosis."}]'::jsonb
      WHERE EXISTS (SELECT 1 FROM messages m WHERE m.thread_id=t.id AND m.role='assistant' AND m.content<>'')""")
    # Old pending plans lack both the hash and Kubernetes preconditions.
    op.execute("UPDATE approvals SET status='expired' WHERE status='pending'")
    op.execute("""
    CREATE FUNCTION protect_approval_plan() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF ROW(NEW.plan, NEW.plan_digest, NEW.kind, NEW.namespace, NEW.target,
             NEW.danger, NEW.requested_by, NEW.requested_by_email, NEW.risk_flags,
             NEW.thread_id, NEW.expires_at, NEW.diff, NEW.dry_run_output)
         IS DISTINCT FROM
         ROW(OLD.plan, OLD.plan_digest, OLD.kind, OLD.namespace, OLD.target,
             OLD.danger, OLD.requested_by, OLD.requested_by_email, OLD.risk_flags,
             OLD.thread_id, OLD.expires_at, OLD.diff, OLD.dry_run_output) THEN
        RAISE EXCEPTION 'Approval plan is immutable; create a new proposal';
      END IF;
      RETURN NEW;
    END $$;
    """)
    op.execute("""CREATE TRIGGER approval_plan_immutable BEFORE UPDATE ON approvals
    FOR EACH ROW EXECUTE FUNCTION protect_approval_plan()""")


def downgrade():
    op.execute("DROP TRIGGER approval_plan_immutable ON approvals")
    op.execute("DROP FUNCTION protect_approval_plan()")
    op.drop_column("chat_threads", "security_flags")
    op.drop_column("messages", "security_flags")
    op.drop_column("approvals", "plan_digest")
