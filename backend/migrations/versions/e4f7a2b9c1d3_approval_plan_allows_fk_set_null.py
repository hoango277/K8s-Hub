"""Let ON DELETE SET NULL through the approval-plan trigger.

d28a6c9e4102 made the plan of an approval immutable, but listed `thread_id` and
`requested_by` among the frozen columns. Both are foreign keys with ON DELETE
SET NULL, so deleting a conversation that produced an approval (DELETE
/chat/threads/{id}) made PostgreSQL update the row to thread_id = NULL, the
trigger refused it and the whole delete failed. The same would happen to a
user row deleted by hand.

Clearing either column to NULL is what the foreign keys do and changes nothing
about what runs; pointing it at another thread or user still raises, as does
any change to the plan itself. Approval rows are never deleted (they are the
audit log), so losing the link to a deleted conversation is the intended
outcome.
"""

from alembic import op

revision = "e4f7a2b9c1d3"
down_revision = "d28a6c9e4102"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE OR REPLACE FUNCTION protect_approval_plan() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF ROW(NEW.plan, NEW.plan_digest, NEW.kind, NEW.namespace, NEW.target,
             NEW.danger, NEW.requested_by_email, NEW.risk_flags,
             NEW.expires_at, NEW.diff, NEW.dry_run_output)
         IS DISTINCT FROM
         ROW(OLD.plan, OLD.plan_digest, OLD.kind, OLD.namespace, OLD.target,
             OLD.danger, OLD.requested_by_email, OLD.risk_flags,
             OLD.expires_at, OLD.diff, OLD.dry_run_output)
         OR (NEW.thread_id IS DISTINCT FROM OLD.thread_id AND NEW.thread_id IS NOT NULL)
         OR (NEW.requested_by IS DISTINCT FROM OLD.requested_by AND NEW.requested_by IS NOT NULL)
      THEN
        RAISE EXCEPTION 'Approval plan is immutable; create a new proposal';
      END IF;
      RETURN NEW;
    END $$;
    """)


def downgrade():
    op.execute("""
    CREATE OR REPLACE FUNCTION protect_approval_plan() RETURNS trigger LANGUAGE plpgsql AS $$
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
