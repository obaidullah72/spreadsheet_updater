"""PostgreSQL organization records and independent synchronization state."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    pass


class Organization(Base):
    __tablename__ = "spreadsheet_organizations"

    organization_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    ein: Mapped[str] = mapped_column(String(9), unique=True)
    name: Mapped[str] = mapped_column(Text)
    data: Mapped[dict] = mapped_column(JSONB)
    is_demo: Mapped[bool] = mapped_column(Boolean, default=False)
    db_status: Mapped[str] = mapped_column(String(16))
    db_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    db_error: Mapped[str | None] = mapped_column(Text)
    sheet_status: Mapped[str] = mapped_column(String(16), default="pending")
    sheet_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sheet_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
