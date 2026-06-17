"""
Helpers for exporting ORM rows to Excel (timezone-safe, JSON-safe).
"""
from __future__ import annotations

import io
import json
from datetime import date, datetime, time
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

import pandas as pd
from sqlalchemy.orm import Session

from db.models import (
    CallMetadata,
    Conversation,
    Customer,
    CustomerFeedback,
    TelephonicReport,
)

IST = ZoneInfo("Asia/Kolkata")

EXPORT_TABLES: dict[str, dict[str, Any]] = {
    "customer": {
        "label": "Customer Master",
        "model": Customer,
        "date_column": "uploaded_at",
    },
    "call_metadata": {
        "label": "Call History",
        "model": CallMetadata,
        "date_column": "created_at",
        "status_column": "call_status",
    },
    "conversation": {
        "label": "Chat Transcripts",
        "model": Conversation,
        "date_column": "created_at",
    },
    "customer_feedback": {
        "label": "Feedback Data",
        "model": CustomerFeedback,
        "date_column": "created_at",
        "status_column": "disposition",
    },
    "telephonic_report": {
        "label": "Telephonic Report",
        "model": TelephonicReport,
        "date_column": "created_at",
        "status_column": "call_status",
    },
}


def serialize_cell(value: Any) -> Any:
    """Convert ORM values to Excel-safe scalars (IST wall time for datetimes)."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value.astimezone(IST) if value.tzinfo else value.replace(tzinfo=IST)
        return dt.replace(tzinfo=None)
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, time):
        return value.strftime("%H:%M:%S")
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, bool):
        return value
    return value


def rows_to_records(rows: Iterable[Any]) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    for row in rows:
        records.append(
            {
                col.name: serialize_cell(getattr(row, col.name))
                for col in row.__table__.columns
            }
        )
    return records


def parse_date_range(start: str, end: str) -> tuple[datetime | None, datetime | None]:
    start_dt = end_dt = None
    if start:
        try:
            start_dt = datetime.strptime(start.strip(), "%Y-%m-%d").replace(tzinfo=IST)
        except ValueError:
            pass
    if end:
        try:
            end_dt = datetime.strptime(end.strip(), "%Y-%m-%d").replace(
                hour=23, minute=59, second=59, microsecond=999999, tzinfo=IST
            )
        except ValueError:
            pass
    return start_dt, end_dt


def query_export_rows(
    db: Session,
    table: str,
    *,
    start: str = "",
    end: str = "",
    disposition: str = "All",
    call_status: str = "All",
) -> tuple[list[dict[str, Any]], str]:
    """Return serialized rows and a human-readable sheet label."""
    spec = EXPORT_TABLES.get(table)
    if spec is None:
        raise ValueError(f"Unsupported export table: {table}")

    model = spec["model"]
    query = db.query(model)

    date_column_name = spec.get("date_column")
    start_dt, end_dt = parse_date_range(start, end)
    date_column = getattr(model, date_column_name, None) if date_column_name else None
    if date_column is not None:
        if start_dt is not None:
            query = query.filter(date_column >= start_dt)
        if end_dt is not None:
            query = query.filter(date_column <= end_dt)

    status_column_name = spec.get("status_column")
    status_value = disposition if table == "customer_feedback" else call_status
    if status_column_name and status_value and status_value != "All":
        status_column = getattr(model, status_column_name)
        query = query.filter(status_column == status_value)

    if date_column is not None:
        query = query.order_by(date_column.desc())
    rows = query.all()
    return rows_to_records(rows), spec["label"]


def build_excel_response(records: Sequence[dict[str, Any]], sheet_name: str) -> io.BytesIO:
    df = pd.DataFrame(list(records)) if records else pd.DataFrame()
    output = io.BytesIO()
    safe_sheet = sheet_name[:31] or "Data"
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name=safe_sheet)
    output.seek(0)
    return output
