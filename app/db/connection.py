"""Lazy PostgreSQL pooling and sanitized failure handling."""

from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.exceptions import SpreadsheetError


class Database:
    def __init__(self, url: str | None):
        self.engine = None
        self.error = "PostgreSQL DATABASE_URL is not configured"
        if url:
            self.error = "PostgreSQL DATABASE_URL is invalid"
            try:
                parsed = make_url(url)
                if parsed.get_backend_name() == "postgresql":
                    self.engine = create_engine(
                        parsed.set(drivername="postgresql+psycopg"), pool_pre_ping=True,
                        pool_timeout=5, connect_args={"connect_timeout": 5}, hide_parameters=True,
                    )
                    self.error = None
            except (ArgumentError, ValueError):
                pass

    @contextmanager
    def transaction(self):
        if self.engine is None:
            raise SpreadsheetError(self.error, 503)
        try:
            with Session(self.engine, expire_on_commit=False) as session, session.begin():
                yield session
        except IntegrityError as exc:
            if getattr(exc.orig, "sqlstate", None) == "23505":
                raise SpreadsheetError("Organization ID or EIN already exists", 409) from None
            raise SpreadsheetError("PostgreSQL rejected the organization record", 503) from None
        except SQLAlchemyError:
            raise SpreadsheetError("PostgreSQL operation failed", 503) from None

    def status(self):
        try:
            with self.transaction() as session:
                session.execute(text("SELECT 1"))
        except SpreadsheetError as exc:
            return {"type": "postgresql", "status": "unavailable", "error": str(exc)}
        return {"type": "postgresql", "status": "connected"}
