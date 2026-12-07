"""Persistent account notices and their pagination generation."""

from datetime import datetime
from importlib import import_module

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    event,
    inspect,
)
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


class AccountNotice(Base):
    """Work event references and the account's monotonically consumed receipt phase."""
    __tablename__ = "account_work_notice"
    __table_args__ = (
        Index("ix_account_work_notice_page", "user_id", "at", "id"),
        Index("ix_account_work_notice_task_owner", "task_id", "user_id"),
    )
    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    id: Mapped[str] = mapped_column(String(256), primary_key=True)
    kind: Mapped[str] = mapped_column(String(32))
    task_id: Mapped[str | None] = mapped_column(String(36))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    read_level: Mapped[int] = mapped_column(Integer, default=0)
    dismissed_level: Mapped[int] = mapped_column(Integer, default=0)


class AccountNoticeGeneration(Base):
    __tablename__ = "account_notice_generation"
    user_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    revision: Mapped[int] = mapped_column(BigInteger)


class AccountNoticeGenerationEpoch(Base):
    __tablename__ = "account_notice_generation_epoch"
    __table_args__ = (CheckConstraint("id = 1", name="ck_account_notice_generation_epoch_singleton"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[str] = mapped_column(String(32))


@event.listens_for(Base.metadata, "after_create")
def _notice_generation_for_create_all(metadata, connection, tables, **_):
    # Tests and pre-Alembic adoption also build a schema through create_all.
    generation_tables = {AccountNoticeGeneration.__table__, AccountNoticeGenerationEpoch.__table__}
    if generation_tables.isdisjoint(tables):
        return
    required = {table.name for table in generation_tables} | {"account_work_notice", "mate_message", "task"}
    if required.issubset(inspect(connection).get_table_names()):
        migration = import_module("migrations.versions.0104_account_notice_generation")
        migration.install_triggers(connection)
