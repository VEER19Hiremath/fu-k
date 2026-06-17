"""
TelephonicReport ORM model.

Maps to: telephonic_report
Stores telephony/CDR-style call report rows (e.g. SmartFlo export fields).
"""
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import BigInteger, Column, DateTime, Index, Integer, String, Text

from db.database import Base


def _now_ist():
    return datetime.now(ZoneInfo("Asia/Kolkata"))


class TelephonicReport(Base):
    __tablename__ = "telephonic_report"

    id = Column(BigInteger, primary_key=True, autoincrement=True)

    direction = Column(String(30))
    call_status = Column(String(50))
    call_id = Column(String(64), unique=True, index=True)
    report_time = Column(DateTime(timezone=True))
    customer_number = Column(String(32))
    did = Column(String(32))
    hangup_cause = Column(String(100))
    call_start_time = Column(DateTime(timezone=True))
    call_end_time = Column(DateTime(timezone=True))
    conversation_duration = Column(Integer)
    call_duration = Column(Integer)
    recording = Column(Text)
    reason_key = Column(String(100))
    circle = Column(String(100))
    operator = Column(String(100))
    hold_duration = Column(Integer)
    hold_count = Column(Integer)

    created_at = Column(
        DateTime(timezone=True),
        default=_now_ist,
        nullable=False,
    )

    __table_args__ = (
        Index("idx_telephonic_report_customer_number", "customer_number"),
        Index("idx_telephonic_report_created", "created_at"),
    )
