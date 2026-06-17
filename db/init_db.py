"""
Initialize the database by creating all tables defined in the ORM models.

Run directly:
    python -m db.init_db
"""
from dotenv import load_dotenv
from sqlalchemy import text

from db.database import engine, Base

# Import every model so SQLAlchemy's metadata registry is fully populated
# before create_all() is called.
from db.models import (  # noqa: F401
    Customer,
    CallMetadata,
    Conversation,
    CustomerFeedback,
    TelephonicReport,
)

load_dotenv()


def apply_customer_data_schema_patches(eng=None) -> None:
    """Add customer_data columns missing on legacy Postgres tables (idempotent)."""
    bind = eng or engine
    if bind.dialect.name != "postgresql":
        return
    with bind.begin() as conn:
        conn.execute(
            text("ALTER TABLE customer_data ADD COLUMN IF NOT EXISTS emi TEXT")
        )
        conn.execute(
            text("ALTER TABLE customer_data ADD COLUMN IF NOT EXISTS payment_amount TEXT")
        )


def apply_customer_feedback_schema_patches(eng=None) -> None:
    """
    Align legacy Postgres customer_feedback tables with the ORM (idempotent).

    SQLAlchemy create_all() never adds columns or widens types on existing tables.
    """
    bind = eng or engine
    if bind.dialect.name != "postgresql":
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "sub_sub_disposition VARCHAR(100)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS remark TEXT"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "fe_payment_channel VARCHAR(50)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "fe_online_payment_to VARCHAR(50)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "fe_cash_receipt_provided VARCHAR(20)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS callback_date DATE"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS callback_time TIME"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "callback_status VARCHAR(20)"
            )
        )
        conn.execute(
            text(
                "ALTER TABLE customer_feedback ADD COLUMN IF NOT EXISTS "
                "callback_dialed_at TIMESTAMPTZ"
            )
        )
        conn.execute(
            text(
                "CREATE INDEX IF NOT EXISTS idx_feedback_callback_status "
                "ON customer_feedback (callback_status)"
            )
        )
        conn.execute(
            text(
                """
                UPDATE customer_feedback
                SET callback_status = 'scheduled'
                WHERE disposition = 'Call Back'
                  AND callback_date IS NOT NULL
                  AND callback_time IS NOT NULL
                  AND (callback_status IS NULL OR callback_status = '')
                """
            )
        )
        conn.execute(
            text(
                """
                ALTER TABLE customer_feedback
                  ALTER COLUMN customer_phone TYPE VARCHAR(32),
                  ALTER COLUMN payee_contact TYPE TEXT USING payee_contact::text,
                  ALTER COLUMN payment_amount TYPE TEXT USING payment_amount::text,
                  ALTER COLUMN field_executive_contact TYPE TEXT USING field_executive_contact::text,
                  ALTER COLUMN remark TYPE TEXT USING remark::text
                """
            )
        )


def apply_telephonic_report_schema_patches(eng=None) -> None:
    """
    Dedupe telephonic_report rows and enforce unique call_id (idempotent).

    Duplicate rows (same call_id) are removed, keeping the row with the highest id.
    SQLAlchemy create_all() does not add unique constraints to existing tables.
    """
    bind = eng or engine
    if bind.dialect.name != "postgresql":
        return
    with bind.begin() as conn:
        conn.execute(
            text(
                """
                DELETE FROM telephonic_report a
                USING telephonic_report b
                WHERE a.call_id IS NOT NULL
                  AND a.call_id = b.call_id
                  AND a.id < b.id
                """
            )
        )
        conn.execute(
            text(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS uq_telephonic_report_call_id
                ON telephonic_report (call_id)
                WHERE call_id IS NOT NULL
                """
            )
        )


def init_db() -> None:
    """Create all database tables from ORM models (no-op if they already exist)."""
    print("Creating database tables...")
    try:
        Base.metadata.create_all(bind=engine)
        apply_customer_data_schema_patches(engine)
        apply_customer_feedback_schema_patches(engine)
        apply_telephonic_report_schema_patches(engine)
        print("Database tables created successfully.")
    except Exception as exc:
        print(f"Error creating tables: {exc}")
        raise


if __name__ == "__main__":
    init_db()
