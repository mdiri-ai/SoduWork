"""Check signed bookmark bounds and PostgreSQL revision lock ordering."""

import asyncio
import os
import unittest
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from importlib import import_module
from types import SimpleNamespace

from alembic.migration import MigrationContext
from alembic.operations import Operations
from app import models
from app.services import account_notice_cursor as cursor
from app.services import account_notices as notices
from fastapi import HTTPException
from sqlalchemy import delete, insert, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


def _source_tables():
    tables = {model.__table__ for model in (
        models.User, models.Client, models.Task, models.MateMessage, models.AccountNotice, models.AccountNoticeGeneration,
        models.AccountNoticeGenerationEpoch,
    )}
    pending = list(tables)
    while pending:
        for foreign_key in pending.pop().foreign_keys:
            target = foreign_key.column.table
            if target not in tables:
                tables.add(target)
                pending.append(target)
    return list(tables)


@asynccontextmanager
async def _postgres_notice_engine(url):
    name = f"notice_generation_test_{uuid.uuid4().hex}"
    admin = create_async_engine(url)
    engine = create_async_engine(url, connect_args={"server_settings": {"search_path": name}})
    try:
        async with admin.begin() as conn:
            await conn.execute(text(f"CREATE SCHEMA {name}"))
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: models.Base.metadata.create_all(sync, tables=_source_tables()))
        yield engine
    finally:
        await engine.dispose()
        async with admin.begin() as conn:
            await conn.execute(text(f"DROP SCHEMA IF EXISTS {name} CASCADE"))
        await admin.dispose()


async def _verify_postgres_orders(url):
    async with _postgres_notice_engine(url) as engine:
        ready = [asyncio.Event(), asyncio.Event()]

        async def publish(index, owners):
            async with engine.begin() as conn:
                for position, owner in enumerate(owners):
                    key = f"msg-{index}-{position}"
                    await conn.execute(insert(models.MateMessage).values(
                        id=key, client_message_id=key, sender_id=owner, recipient_id="recipient",
                    ))
                    if position == 0:
                        ready[index].set()
                        await asyncio.wait_for(ready[1 - index].wait(), timeout=10)

        await asyncio.wait_for(asyncio.gather(
            publish(0, ("author-a", "author-b")),
            publish(1, ("author-b", "author-a")),
        ), timeout=15)

        version = models.AccountNoticeGeneration
        async with engine.connect() as conn:
            counters = (await conn.execute(select(version.user_id, version.revision)
                                           .order_by(version.user_id))).all()
            assert counters == [("author-a", 2), ("author-b", 2)]
            assert await conn.scalar(text("SELECT COUNT(*) FROM account_notice_generation_pending")) == 0


async def _assert_http_error(response, status, code=None):
    try:
        await response
    except HTTPException as error:
        assert error.status_code == status
        if code:
            assert error.detail["code"] == code
    else:
        raise AssertionError(f"Expected HTTP {status}")


async def _seed_receipts(engine, count):
    stamp = datetime(2026, 2, 1, tzinfo=timezone.utc)
    async with engine.begin() as conn:
        await conn.execute(insert(models.User).values(id="author-a", username="author-a", is_active=True))
        for number in range(count):
            key = f"original-{number}"
            await conn.execute(insert(models.MateMessage).values(
                id=key, client_message_id=key, sender_id="author-a", recipient_id="recipient",
                created_at=stamp + timedelta(seconds=number),
            ))
    return stamp


async def _verify_postgres_handoff_race(url, *, remove):
    async with _postgres_notice_engine(url) as engine:
        stamp = await _seed_receipts(engine, 1)
        task_id = "handoff-race"
        async with engine.begin() as conn:
            await conn.execute(insert(models.Task).values(
                id=task_id, title="Handoff", status="doing", created_by="author-a",
                actual_start_at=stamp + timedelta(days=1),
            ))

        sessions = async_sessionmaker(engine, expire_on_commit=False)
        client = SimpleNamespace(user_ref="author-a")
        change = delete(models.Task) if remove else update(models.Task).values(created_by="author-b")
        async with engine.begin() as task_change:
            await task_change.execute(change.where(models.Task.id == task_id))
            async with sessions() as writer:
                previous_task = await writer.get(models.Task, task_id)
                reference, _ = notices.event_id(previous_task, "doing")
                reconciled = await notices.reconcile(writer, client, {"items": [{"id": reference}]})
                assert reconciled["localOnly"] == []
            async with sessions() as reader:
                first = await notices.page(reader, client, 1, "")
                assert first["items"][0]["id"] == reference
                assert first["items"][0]["taskId"] == task_id
                assert first["nextCursor"]

        async with sessions() as reader:
            await _assert_http_error(notices.page(reader, client, 1, first["nextCursor"]), 409,
                                     "account_notice_cursor_expired")
            refreshed = await notices.page(reader, client, 2, "")
            if remove:
                assert refreshed["items"][0]["id"] == reference
                assert refreshed["items"][0]["taskId"] is None
            else:
                assert [item["sourceMessageId"] for item in refreshed["items"]] == ["original-0"]


async def _verify_epoch_rotation():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    migration = import_module("migrations.versions.0104_account_notice_generation")

    def rebuild(conn):
        with Operations.context(MigrationContext.configure(conn)):
            migration.downgrade()
            assert not conn.execute(text("SELECT name FROM sqlite_master WHERE "
                "name LIKE 'soduwork_notice_revision_%' OR name LIKE 'account_notice_generation%' "
                "OR name = 'ix_account_work_notice_task_owner'")).all()
            migration.upgrade()

    try:
        async with engine.begin() as conn:
            await conn.run_sync(lambda sync: models.Base.metadata.create_all(sync, tables=_source_tables()))
        await _seed_receipts(engine, 2)
        async with engine.begin() as conn:
            await conn.run_sync(rebuild)

        sessions = async_sessionmaker(engine)
        client = SimpleNamespace(user_ref="author-a")
        async with sessions() as reader:
            first = await notices.page(reader, client, 1, "")
            epoch = await reader.get(models.AccountNoticeGenerationEpoch, 1)
            assert cursor.decode(client.user_ref, epoch.value, first["nextCursor"])[0] == 0

        async with engine.begin() as conn:
            await conn.run_sync(rebuild)
        async with sessions() as reader:
            await _assert_http_error(notices.page(reader, client, 1, first["nextCursor"]), 400)
            refreshed = await notices.page(reader, client, 2, "")
            assert [item["sourceMessageId"] for item in refreshed["items"]] == ["original-1", "original-0"]
    finally:
        await engine.dispose()


class AccountNoticeGenerationTests(unittest.TestCase):
    def test_long_unicode_cursor_round_trips_with_full_precision(self):
        identity = "\U0001F4E8" * 256
        stamp = datetime(2026, 2, 1, 3, 4, 5, 678901, tzinfo=timezone.utc)
        generation = 2**64 - 1
        epoch = "e" * 32
        encoded = cursor.encode("owner", epoch, generation, stamp, identity)
        assert len(encoded) == 1433
        assert len(encoded) <= cursor.MAX_LENGTH
        assert cursor.decode("owner", epoch, encoded) == (generation, stamp, identity)
        with self.assertRaises(HTTPException) as failure:
            cursor.decode("unrelated", epoch, encoded)
        assert failure.exception.status_code == 400


    @unittest.skipUnless(os.getenv("SODUWORK_NOTICE_TEST_DATABASE_URL"), "isolated PostgreSQL URL unavailable")
    def test_postgres_opposite_source_write_orders_commit_without_deadlock(self):
        asyncio.run(_verify_postgres_orders(os.environ["SODUWORK_NOTICE_TEST_DATABASE_URL"]))

    @unittest.skipUnless(os.getenv("SODUWORK_NOTICE_TEST_DATABASE_URL"), "isolated PostgreSQL URL unavailable")
    def test_postgres_concurrent_handoff_import_expires_cursor_on_reassignment(self):
        asyncio.run(asyncio.wait_for(_verify_postgres_handoff_race(
            os.environ["SODUWORK_NOTICE_TEST_DATABASE_URL"], remove=False), timeout=20))

    @unittest.skipUnless(os.getenv("SODUWORK_NOTICE_TEST_DATABASE_URL"), "isolated PostgreSQL URL unavailable")
    def test_postgres_concurrent_handoff_import_expires_cursor_on_delete(self):
        asyncio.run(asyncio.wait_for(_verify_postgres_handoff_race(
            os.environ["SODUWORK_NOTICE_TEST_DATABASE_URL"], remove=True), timeout=20))

    def test_downgrade_and_reupgrade_expire_preexisting_generation_zero_cursor(self):
        asyncio.run(_verify_epoch_rotation())
