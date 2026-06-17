"""
CustomerFeedback ORM model.

Maps to: customer_feedback
One row per call outcome — stores all structured data collected by the agent
plus post-call disposition fields filled by the ops team.

Links to CallMetadata (via call_id) and Customer (via agreement_no).

Missing columns / narrow varchar widths on legacy Postgres are fixed idempotently by
`apply_customer_feedback_schema_patches()` (runs after create_all on bridge-api startup
and when using `python -m db.init_db`).
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    String,
    Text,
    Time,
)
from sqlalchemy.orm import relationship

from db.database import Base


def _now_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata"))


class CustomerFeedback(Base):
    __tablename__ = "customer_feedback"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    call_id = Column(
        String(64),
        ForeignKey("call_metadata.call_id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    agreement_no = Column(
        String(64),
        ForeignKey("customer_data.agreement_no", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    customer_phone = Column(String(32))

    identity_confirmed = Column(Boolean)
    loan_taken = Column(Boolean)
    last_month_payment = Column(Boolean)

    payee = Column(String(100))
    payee_name = Column(String(100))
    payee_contact = Column(Text)

    payment_date = Column(Date)
    payment_amount = Column(Text)
    payment_mode = Column(String(50))
    payment_reason = Column(String(150))

    field_executive_name = Column(String(100))
    field_executive_contact = Column(Text)
    fe_payment_channel = Column(String(50))
    fe_online_payment_to = Column(String(50))
    fe_cash_receipt_provided = Column(String(20))

    customer_name = Column(String(150))
    disposition = Column(String(100))
    sub_disposition = Column(String(100))
    sub_sub_disposition = Column(String(100))
    remark = Column(Text)

    campaign_name = Column(String(100), default="PL")
    callback_date = Column(Date)
    callback_time = Column(Time)
    callback_status = Column(String(20), index=True)
    callback_dialed_at = Column(DateTime(timezone=True))

    started_at = Column(DateTime(timezone=True))
    created_at = Column(
        DateTime(timezone=True),
        default=_now_ist,
        nullable=False,
    )
    call_timestamp = Column(DateTime(timezone=True))

    conversation_json = Column(JSON)
    conversation_id = Column(String(64))

    call_record = relationship("CallMetadata", back_populates="feedbacks")
    customer = relationship("Customer", back_populates="feedbacks")

    __table_args__ = (
        Index("idx_feedback_call_id", "call_id"),
        Index("idx_feedback_agreement", "agreement_no"),
        Index("idx_feedback_phone", "customer_phone"),
        Index("idx_feedback_created", "created_at"),
        Index("idx_feedback_disposition", "disposition"),
    )
