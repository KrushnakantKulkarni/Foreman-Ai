"""Add verified mailboxes and controlled email delivery reservations."""

import sqlalchemy as sa
from alembic import op

revision = "b009_email_delivery"
down_revision = "b007a_budget_reservations"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("verified_email", sa.String(255)))
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True)))
    op.create_check_constraint(
        "ck_users_mailbox_verification",
        "users",
        "(verified_email IS NULL AND email_verified_at IS NULL) OR "
        "(verified_email IS NOT NULL AND verified_email = email AND email_verified_at IS NOT NULL)",
    )
    op.execute("""
        CREATE FUNCTION foreman_clear_mailbox_verification() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            NEW.verified_email := NULL;
            NEW.email_verified_at := NULL;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER clear_mailbox_verification
        BEFORE UPDATE OF email ON users FOR EACH ROW
        WHEN (OLD.email IS DISTINCT FROM NEW.email)
        EXECUTE FUNCTION foreman_clear_mailbox_verification()
    """)
    op.add_column("approvals", sa.Column("delivery_mode", sa.String(12)))
    op.create_check_constraint(
        "ck_approvals_delivery_mode", "approvals", "delivery_mode IN ('simulated', 'real')",
    )
    op.create_table(
        "email_delivery_reservations",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("approval_id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("admission_date", sa.Date(), nullable=False),
        sa.Column("admitted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("dispatch_started_at", sa.DateTime(timezone=True)),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.Column("provider_message_id", sa.String(255)),
        sa.UniqueConstraint("user_id", name="uq_email_delivery_user"),
        sa.UniqueConstraint("approval_id", name="uq_email_delivery_approval"),
        sa.CheckConstraint(
            "(outcome = 'uncertain' AND provider_message_id IS NULL) OR "
            "(outcome = 'rejected' AND settled_at IS NOT NULL AND provider_message_id IS NULL) OR "
            "(outcome = 'provider_accepted' AND dispatch_started_at IS NOT NULL "
            "AND settled_at IS NOT NULL AND provider_message_id IS NOT NULL)",
            name="ck_email_delivery_outcome",
        ),
    )
    op.create_index("ix_email_delivery_admission_date", "email_delivery_reservations", ["admission_date"])
    install_email_ledger_guards()


def install_email_ledger_guards():
    op.execute("""
        CREATE FUNCTION foreman_guard_email_reservation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'INSERT' THEN
                IF NEW.outcome <> 'uncertain' OR NEW.dispatch_started_at IS NOT NULL
                   OR NEW.settled_at IS NOT NULL THEN
                    RAISE EXCEPTION 'New email reservation must be unclaimed';
                END IF;
                RETURN NEW;
            END IF;
            IF TG_OP <> 'UPDATE' THEN
                RAISE EXCEPTION 'Email reservations cannot be removed';
            END IF;
            IF ROW(OLD.id, OLD.user_id, OLD.approval_id, OLD.run_id, OLD.admission_date, OLD.admitted_at)
               IS DISTINCT FROM
               ROW(NEW.id, NEW.user_id, NEW.approval_id, NEW.run_id, NEW.admission_date, NEW.admitted_at)
               OR OLD.settled_at IS NOT NULL OR OLD.outcome <> 'uncertain' THEN
                RAISE EXCEPTION 'Email reservation identity or settled outcome cannot change';
            END IF;
            IF NEW.settled_at IS NULL THEN
                IF OLD.dispatch_started_at IS NOT NULL OR NEW.dispatch_started_at IS NULL THEN
                    RAISE EXCEPTION 'Email dispatch can be claimed only once';
                END IF;
            ELSIF OLD.dispatch_started_at IS DISTINCT FROM NEW.dispatch_started_at
                  OR (OLD.dispatch_started_at IS NULL AND NEW.outcome <> 'rejected') THEN
                RAISE EXCEPTION 'Invalid email settlement transition';
            END IF;
            RETURN NEW;
        END;
        $$
    """)
    op.execute("""
        CREATE TRIGGER guard_email_reservation_write
        BEFORE INSERT OR UPDATE ON email_delivery_reservations FOR EACH ROW
        EXECUTE FUNCTION foreman_guard_email_reservation()
    """)
    op.execute("""
        CREATE TRIGGER guard_email_reservation_remove
        BEFORE DELETE OR TRUNCATE ON email_delivery_reservations FOR EACH STATEMENT
        EXECUTE FUNCTION foreman_guard_email_reservation()
    """)


def downgrade():
    op.execute("LOCK TABLE email_delivery_reservations IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM email_delivery_reservations) THEN
                RAISE EXCEPTION 'Email reservations exist; retain the B009 ledger';
            END IF;
        END;
        $$
    """)
    op.drop_table("email_delivery_reservations")
    op.execute("DROP FUNCTION foreman_guard_email_reservation()")
    op.drop_constraint("ck_approvals_delivery_mode", "approvals", type_="check")
    op.drop_column("approvals", "delivery_mode")
    op.execute("DROP TRIGGER clear_mailbox_verification ON users")
    op.execute("DROP FUNCTION foreman_clear_mailbox_verification()")
    op.drop_constraint("ck_users_mailbox_verification", "users", type_="check")
    op.drop_column("users", "email_verified_at")
    op.drop_column("users", "verified_email")
