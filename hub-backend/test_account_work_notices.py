"""Account notice projection and legacy PC-history reconciliation."""
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app import models
from app.project_context_models import ProjectMemoryCapsule
from app.services import account_notices as notices
from app.services import task_status


class AccountNoticeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        tables = {m.__table__ for m in (models.User, models.Client, models.Task, models.AccountNotice,
                  models.AccountNoticeGeneration, models.AccountNoticeGenerationEpoch, models.MateMessage, models.TaskEvent,
                  models.Milestone, ProjectMemoryCapsule)}
        pending = list(tables)
        while pending:
            for fk in pending.pop().foreign_keys:
                if fk.column.table not in tables:
                    tables.add(fk.column.table)
                    pending.append(fk.column.table)
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda c: models.Base.metadata.create_all(c, tables=list(tables)))
        self.session = async_sessionmaker(self.engine, expire_on_commit=False)()
        self.pc = SimpleNamespace(user_ref="author")
        self.phone = SimpleNamespace(user_ref="author")
        self.other = SimpleNamespace(user_ref="other")
        self.session.add_all([models.User(id=x, username=x, is_active=True) for x in ("author", "other", "worker")])
        await self.session.commit()
        self.at = datetime(2026, 2, 1, tzinfo=timezone.utc)
        self.task = models.Task(id="task", title="Shared result", status="doing",
                                created_by="author", owner_user_id="worker", actual_start_at=self.at)
        self.session.add(self.task)
        await self.session.commit()
        self.key = notices.event_id(self.task, "doing")[0]

    async def asyncTearDown(self):
        await self.session.close()
        await self.engine.dispose()

    async def inbox(self, client=None, limit=100, before=""):
        return await notices.page(self.session, client or self.pc, limit, before)

    async def import_refs(self, *items, client=None):
        return await notices.reconcile(self.session, client or self.pc, {"items": list(items)})

    async def test_authorized_legacy_only_and_commit_fanout_when_changed(self):
        bad = self.key.replace("doing", "done")
        deleted = self.key.replace('"task"', '"deleted"')
        self.assertEqual((await self.import_refs({"id": self.key}, client=self.other))["localOnly"], [self.key])
        with patch.object(notices.client_domain_events, "account_changed") as notify:
            result = await self.import_refs({"id": self.key}, {"id": bad}, {"id": deleted})
            self.assertEqual(result["localOnly"], [bad, deleted])
            await self.import_refs({"id": self.key})
            self.assertEqual(notify.await_count, 1)
            page = await self.inbox(self.phone)
            self.assertEqual(page["unreadCount"], 1)
            self.assertEqual(page["items"][0]["id"], self.key)
            self.assertEqual((await self.inbox(self.other))["items"], [])
            with self.assertRaises(HTTPException):
                await notices.mark_read(self.session, self.other, {"id": self.key})
            self.assertTrue((await notices.mark_read(self.session, self.phone, {"id": self.key}))["read"])
            self.assertEqual((await self.inbox())["unreadCount"], 0)
            await self.import_refs({"id": self.key, "read": False})
            self.assertEqual(notify.await_count, 2)
            await self.import_refs({"id": self.key, "dismissed": True})
            self.assertEqual((await self.inbox())["items"], [])
            await self.session.delete(self.task)
            await self.session.commit()
            self.assertEqual((await self.import_refs({"id": self.key}))["localOnly"], [])

    async def test_confirmed_event_remains_readable_without_deleted_task_or_cross_account_link(self):
        await self.import_refs({"id": self.key})
        await self.session.delete(self.task)
        await self.session.commit()
        row = (await self.inbox(self.phone))["items"][0]
        self.assertEqual(row["id"], self.key)
        self.assertIsNone(row["taskId"])
        self.assertIn("已删除", row["text"])
        self.assertEqual((await self.inbox(self.other))["items"], [])
        self.assertEqual((await self.import_refs({"id": self.key}, client=self.other))["localOnly"], [self.key])
        self.assertTrue((await notices.mark_read(self.session, self.phone, {"id": self.key}))["read"])
        self.assertEqual((await self.inbox())["unreadCount"], 0)

    async def test_receipt_stage_replay_does_not_consume_newer_phase(self):
        msg = models.MateMessage(id="msg", sender_id="author", recipient_id="worker", text="Original",
                                 client_message_id="m1", status="accepted", created_at=self.at)
        self.session.add(msg)
        await self.session.commit()
        receipt = {"id": "mate_receipt_msg", "status": "accepted"}
        self.assertFalse((await self.inbox(self.phone))["items"][0]["read"])
        await notices.mark_read(self.session, self.phone, receipt)
        self.assertEqual((await self.inbox())["unreadCount"], 0)
        await self.import_refs(dict(receipt, dismissed=True))
        self.assertEqual((await self.inbox())["items"], [])
        msg.delivered_at = self.at + timedelta(seconds=1)
        msg.read_at = self.at + timedelta(seconds=2)
        await self.session.commit()
        self.assertFalse((await notices.mark_read(self.session, self.pc, receipt))["read"])
        current = (await self.inbox())["items"][0]
        self.assertEqual((current["id"], current["status"], current["read"]), (receipt["id"], "read", False))
        self.assertIn("Original", current["text"])
        self.assertEqual(current["sourceMessageId"], msg.id)
        await notices.mark_read(self.session, self.phone, dict(receipt, status="read"))
        self.assertEqual((await self.inbox())["unreadCount"], 0)
        for payload in [dict(receipt, status={}), receipt]:
            with self.assertRaises(HTTPException):
                await notices.mark_read(self.session, self.other, payload)
        with self.assertRaises(HTTPException):
            await notices.mark_read(self.session, self.pc, dict(receipt, status=[]))

    async def receipt_rows(self, count):
        self.session.add_all([
            models.MateMessage(id=f"receipt-{index:03}", sender_id="author", recipient_id="worker",
                               client_message_id=f"receipt-{index:03}",
                               created_at=self.at + timedelta(microseconds=index))
            for index in range(count)
        ])
        await self.session.commit()

    async def assert_cursor_expired(self, cursor, limit=200):
        with self.assertRaises(HTTPException) as caught:
            await self.inbox(limit=limit, before=cursor)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["code"], "account_notice_cursor_expired")

    async def assert_receipt_move_restarts(self, count, limit, target):
        await self.receipt_rows(count)
        first = await self.inbox(limit=limit)
        self.assertEqual(first["items"][-1]["sourceMessageId"], f"receipt-{count - limit:03}")
        worker = SimpleNamespace(user_ref="worker")
        with patch.object(notices.mate_messages, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at + timedelta(days=1)
            await notices.mate_messages.mark_read(self.session, worker, target)
        await self.assert_cursor_expired(first["nextCursor"], limit)

        cursor = ""
        seen = []
        for offset in range(0, count, limit):
            page = await self.inbox(limit=limit, before=cursor)
            seen.extend(row["sourceMessageId"] for row in page["items"])
            cursor = page["nextCursor"]
            self.assertEqual(len(seen), min(offset + limit, count))
        self.assertEqual(cursor, "")
        self.assertEqual(seen[0], target)
        self.assertEqual(set(seen), {f"receipt-{index:03}" for index in range(count)})

    async def test_acknowledging_desktop_page_anchor_requires_refresh(self):
        await self.assert_receipt_move_restarts(401, 200, "receipt-201")

    async def test_acknowledging_unseen_desktop_receipt_requires_refresh(self):
        await self.assert_receipt_move_restarts(401, 200, "receipt-003")

    async def test_acknowledging_mobile_page_anchor_requires_refresh(self):
        await self.assert_receipt_move_restarts(201, 100, "receipt-101")

    async def test_acknowledging_unseen_mobile_receipt_requires_refresh(self):
        await self.assert_receipt_move_restarts(201, 100, "receipt-003")

    async def test_replayed_ack_and_sender_read_marker_preserve_cursor(self):
        await self.receipt_rows(3)
        worker = SimpleNamespace(user_ref="worker")
        with patch.object(notices.mate_messages, "datetime", wraps=datetime) as clock:
            clock.now.return_value = self.at + timedelta(days=1)
            await notices.mate_messages.mark_delivered(self.session, worker, "receipt-002")
        first = await self.inbox(limit=1)
        self.assertEqual(first["items"][0]["sourceMessageId"], "receipt-002")

        await notices.mate_messages.mark_delivered(self.session, worker, "receipt-002")
        await notices.mark_read(self.session, self.pc,
                                {"id": "mate_receipt_receipt-002", "status": "delivered"})
        second = await self.inbox(limit=1, before=first["nextCursor"])
        self.assertEqual(second["items"][0]["sourceMessageId"], "receipt-001")
        self.assertEqual(second["unreadCount"], 2)

    async def test_lifecycle_messages_do_not_change_notification_cursor(self):
        await self.receipt_rows(2)
        first = await self.inbox(limit=1)
        self.session.add(models.MateMessage(id="lifecycle", sender_id="author", recipient_id="worker",
                                           client_message_id="plugin-lifecycle:test",
                                           conversation_id="plugin-lifecycle:test", created_at=self.at))
        await self.session.commit()
        self.assertEqual((await self.inbox(limit=1, before=first["nextCursor"]))["items"][0]["sourceMessageId"],
                         "receipt-000")

    async def test_handoff_eligibility_and_legacy_bookmarks_expire(self):
        await self.import_refs({"id": self.key})
        await self.receipt_rows(2)
        first = await self.inbox(limit=1)
        self.task.created_by = "other"
        await self.session.commit()
        await self.assert_cursor_expired(first["nextCursor"])
        await self.assert_cursor_expired(first["items"][0]["id"])
        self.assertEqual(len((await self.inbox())["items"]), 2)

    async def test_real_transition_pagination_and_disabled_account(self):
        await self.import_refs({"id": self.key})
        with patch.object(notices.client_domain_events, "_queue") as queue:
            self.assertTrue(await task_status.mark(self.session, self.task, "done", engine=True,
                                                   allow_incomplete=True, refresh_memory=False))
            queue.assert_not_called()
            await self.session.commit()
            queue.assert_called_once_with("team-messages", "author", "")
        first = await self.inbox(limit=1)
        self.assertEqual((first["unreadCount"], len(first["items"]), first["items"][0]["kind"]), (2, 1, "handoff.done"))
        second = await self.inbox(limit=1, before=first["nextCursor"])
        self.assertEqual(second["items"][0]["id"], self.key)
        self.assertEqual(second["nextCursor"], "")
        with self.assertRaises(HTTPException):
            await self.inbox(self.other, before=first["nextCursor"])
        self.task.created_by = "other"
        await self.session.commit()
        self.assertEqual((await self.inbox())["items"], [])
        self.assertEqual((await self.inbox(self.other))["items"], [])
        user = await self.session.get(models.User, "author")
        user.is_active = False
        await self.session.commit()
        with self.assertRaises(HTTPException):
            await self.inbox()

    async def test_rolled_back_event_does_not_emit_or_create_a_work_notice(self):
        with patch.object(notices.client_domain_events, "_queue") as queue:
            await notices.record_transition(self.session, self.task, "todo", "doing")
            await self.session.rollback()
            queue.assert_not_called()
        self.assertEqual((await self.inbox())["items"], [])

    async def test_nested_account_hints_follow_the_outer_transaction(self):
        events = notices.client_domain_events
        with patch.object(events, "_queue") as queue:
            async with self.session.begin():
                events.after_commit_account_changed(self.session, "author", "team-messages")
                async with self.session.begin_nested():
                    events.after_commit_account_changed(self.session, "author", "team-messages")
                nested = await self.session.begin_nested()
                events.after_commit_account_changed(self.session, "other", "team-messages")
                await nested.rollback()
                queue.assert_not_called()
            queue.assert_called_once_with("team-messages", "author", "")
            queue.reset_mock()
            outer = await self.session.begin()
            async with self.session.begin_nested():
                events.after_commit_account_changed(self.session, "author", "team-messages")
            await outer.rollback()
            queue.assert_not_called()

    async def test_conversation_runs_do_not_notify_or_reappear_from_pc_history(self):
        for origin in notices.CONVERSATION_ORIGINS:
            with self.subTest(origin=origin):
                self.task.origin = origin
                await notices.record_transition(self.session, self.task, "todo", "doing")
                await self.session.commit()
                self.assertIsNone(await self.session.get(models.AccountNotice, ("author", self.key)))
                self.assertEqual((await self.import_refs({"id": self.key}))["localOnly"], [])
                # Earlier builds created this row and counted it in the unread badge.
                await notices._upsert(self.session, "author", self.key, "handoff.started", "task", self.at)
                await self.session.commit()
                page = await self.inbox()
                self.assertEqual((page["items"], page["unreadCount"]), ([], 0))
                with self.assertRaises(HTTPException):
                    await notices.mark_read(self.session, self.pc, {"id": self.key})
                await self.session.delete(await self.session.get(models.AccountNotice, ("author", self.key)))
                await self.session.commit()
