"""Project membership follows account identities without copying chat content."""
import asyncio
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import FastAPI, Request
from sqlalchemy import URL
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker

from app.account_conversation_models import AccountConversation, ConversationProject, ConversationProjectOrder
from app.conversation_handoff_models import ConversationHandoff
from app.api import conversation_projects
from app.db import Base, get_session
from app.deps import current_client
from app.models import Client, Task
from app.services import client_domain_events
from app.services.auth_principals import DevicePrincipal


class ConversationProjectsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await client_domain_events.stop()
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = URL.create("sqlite+aiosqlite", database=str(Path(directory.name) / "projects.sqlite"))
        self.engine = create_async_engine(database)
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.engine.begin() as connection:
            await connection.run_sync(lambda c: Base.metadata.create_all(c, tables=[
                AccountConversation.__table__, ConversationProject.__table__, ConversationProjectOrder.__table__,
                Client.__table__, Task.__table__, ConversationHandoff.__table__]))
        async with self.sessions() as session:
            session.add_all([Client(id="pc", user_ref="alice", auth_state="active", platform="win32/x64"),
                             Client(id="phone", user_ref="alice", auth_state="active"),
                             Client(id="other", user_ref="bob", auth_state="active")])
            await session.flush()
            session.add_all([Task(id=identity, owner_client_id="pc", owner_user_id="alice", origin="cloud-conversation")
                             for identity in ("one", "task-two")])
            session.add_all([Task(id="local-task", owner_client_id="pc", owner_user_id="alice", origin="local"),
                             Task(id="foreign-cloud", owner_client_id="other", owner_user_id="bob", origin="cloud-conversation")])
            await session.commit()
        app = FastAPI()
        app.include_router(conversation_projects.router)

        async def session():
            async with self.sessions() as value:
                yield value

        async def client(request: Request):
            device = request.headers.get("device", "pc")
            owner = request.headers.get("owner", "alice")
            if request.method == "GET":
                return DevicePrincipal(id=device, user_ref=owner, auth_state="active", auth_version=1)
            return Client(id=device, user_ref=owner,
                          auth_state="active", platform="android" if device == "phone" else "win32/x64")

        app.dependency_overrides[get_session] = session
        app.dependency_overrides[current_client] = client
        self.http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await client_domain_events.stop()
        await self.http.aclose()

    async def test_each_desktop_can_only_order_current_account_projects(self):
        url = "/api/v1/conversation-projects"
        a, b, c = ["project-" + x for x in "abc"]
        for project in (a, b, c):
            response = await self.http.put(url + "/" + project,
                json={"name": project, "revision": 0, "keepEmpty": True})
            self.assertEqual(response.status_code, 200, response.text)

        async def write(ids, revision=0, **headers):
            return await self.http.post(url + "/sidebar-order", json={"ids": ids, "revision": revision}, headers=headers)

        async def read(source="", **headers):
            response = await self.http.get(url, params={"includeEmpty": True, "orderClientId": source}, headers=headers)
            self.assertEqual(response.status_code, 200, response.text)
            return [item["id"] for item in response.json()["items"] if not item["deleted"]]

        self.assertEqual((await write([c, a])).status_code, 200)
        self.assertEqual(await read(device="phone"), [c, a, b])
        self.assertEqual((await write([a, b], device="phone")).status_code, 403)
        self.assertEqual((await write([a, b], device="other", owner="bob")).status_code, 409)
        self.assertEqual((await write([a, b], revision=0)).status_code, 409)
        self.assertEqual(await read("pc", device="other", owner="bob"), [])
        async with self.sessions() as session:
            session.add(Client(id="second", user_ref="alice", auth_state="active", platform="linux"))
            await session.commit()
        self.assertEqual((await write([b, c, a], device="second")).status_code, 200)
        self.assertEqual(await read(device="phone"), [a, b, c])
        self.assertEqual(await read("second", device="phone"), [b, c, a])
        self.assertEqual(await read("pc", device="phone"), [c, a, b])
        await self.http.put(url + "/" + c, json={"name": c, "revision": 1, "deleted": True})
        self.assertEqual(await read("pc", device="phone"), [a, b])

    async def test_committed_edits_wake_only_owner_devices_and_conflicts_do_not_publish(self):
        with patch("app.services.native_discovery.wake", new_callable=AsyncMock) as wake:
            response = await self.http.put("/api/v1/conversation-projects/project-one",
                                           json={"name": "One", "revision": 0, "chatIds": ["cloud-task:one"]})
            self.assertEqual(response.status_code, 200)
            wake.assert_not_awaited()
            await client_domain_events.flush_for_test(self.sessions)
            self.assertEqual(set(response.json()), {"id", "name", "revision", "deleted", "chatIds"})
            self.assertEqual({tuple(call.args) for call in wake.await_args_list},
                             {("pc", "alice", "conversation-projects"),
                              ("phone", "alice", "conversation-projects")})
            wake.reset_mock()
            conflict = await self.http.put("/api/v1/conversation-projects/project-one",
                                           json={"name": "Conflict", "revision": 0})
            self.assertEqual(conflict.status_code, 409)
            await client_domain_events.flush_for_test(self.sessions)
            wake.assert_not_awaited()

    async def test_failed_push_does_not_change_committed_write_response(self):
        with patch("app.services.native_discovery.wake", new_callable=AsyncMock, side_effect=OSError("offline")):
            response = await self.http.put("/api/v1/conversation-projects/project-one",
                                           json={"name": "Saved", "revision": 0, "chatIds": ["cloud-task:one"]})
            await client_domain_events.flush_for_test(self.sessions)
        self.assertEqual(response.status_code, 200)
        rows = (await self.http.get("/api/v1/conversation-projects")).json()["items"]
        self.assertEqual(rows[0]["name"], "Saved")

    async def save(self, body, **headers):
        return await self.http.put("/api/v1/conversation-projects/project-one", json=body, headers=headers)

    async def directory(self, **headers):
        return (await self.http.get("/api/v1/conversation-projects", headers=headers)).json()["items"]

    async def test_batch_persists_all_101_project_creations(self):
        url = "/api/v1/conversation-projects"
        before = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(before.status_code, 200, before.text)
        self.assertEqual(before.json()["items"], [])
        edits = [{"id": f"project-{index:03d}", "name": f"Project {index}", "revision": 0, "keepEmpty": True}
                 for index in range(101)]
        expected = [{"id": edit["id"], "name": edit["name"], "revision": 1, "deleted": False, "chatIds": []}
                    for edit in edits]

        saved = await self.http.post(f"{url}/batch", json={
            "directoryRevision": before.json()["directoryRevision"], "edits": edits,
        })
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertCountEqual(saved.json()["items"], expected)
        readback = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertCountEqual(readback.json()["items"], expected)

    async def batch_fixture(self):
        url = "/api/v1/conversation-projects"
        for project, name, chat in (("project-one", "Source", "one"), ("project-two", "Destination", "task-two")):
            response = await self.http.put(
                f"{url}/{project}",
                json={"name": name, "revision": 0, "chatIds": [f"cloud-task:{chat}"]},
            )
            self.assertEqual(response.status_code, 200, response.text)
        snapshot = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(snapshot.status_code, 200, snapshot.text)
        directory_revision = snapshot.json()["directoryRevision"]
        self.assertIsInstance(directory_revision, str)
        self.assertTrue(directory_revision)
        return url, snapshot.json(), {
            "directoryRevision": directory_revision,
            "edits": [
                {"id": "project-one", "name": "Source", "revision": 1, "chatIds": []},
                {"id": "project-two", "name": "Destination", "revision": 1,
                 "chatIds": ["task:one", "cloud-task:task-two"]},
            ],
        }

    async def test_batch_moves_cloud_member_and_publishes_once_to_owner_devices(self):
        url, _, batch = await self.batch_fixture()
        await client_domain_events.flush_for_test(self.sessions)
        with patch("app.services.native_discovery.wake", new_callable=AsyncMock) as wake:
            response = await self.http.post(f"{url}/batch", json=batch, headers={"device": "phone"})
            self.assertEqual(response.status_code, 200, response.text)
            await client_domain_events.flush_for_test(self.sessions)
            self.assertCountEqual(
                [call.args for call in wake.await_args_list],
                [("pc", "alice", "conversation-projects"), ("phone", "alice", "conversation-projects")],
            )
        items = {item["id"]: item for item in response.json()["items"]}
        self.assertEqual(items["project-one"]["chatIds"], [])
        self.assertTrue(items["project-one"]["deleted"])
        self.assertEqual(items["project-two"]["chatIds"], ["cloud-task:one", "cloud-task:task-two"])
        self.assertEqual({item["revision"] for item in items.values()}, {2})
        readback = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(readback.status_code, 200, readback.text)
        self.assertCountEqual(readback.json()["items"], items.values())

    async def test_batch_edit_conflict_rolls_back_all_rows_and_emits_no_hint(self):
        url, before, batch = await self.batch_fixture()
        batch["edits"][1]["revision"] = 0
        await client_domain_events.flush_for_test(self.sessions)
        with patch("app.services.native_discovery.wake", new_callable=AsyncMock) as wake:
            response = await self.http.post(f"{url}/batch", json=batch)
            self.assertEqual(response.status_code, 409, response.text)
            await client_domain_events.flush_for_test(self.sessions)
            wake.assert_not_awaited()
        after = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json(), before)

    async def test_batch_directory_fence_detects_unrelated_project_legacy_insert(self):
        url, _, batch = await self.batch_fixture()
        created = await self.http.put(
            f"{url}/project-three", json={"name": "Third", "revision": 0, "keepEmpty": True},
        )
        self.assertEqual(created.status_code, 200, created.text)
        before = await self.http.get(url, params={"includeEmpty": True})
        self.assertNotEqual(before.json()["directoryRevision"], batch["directoryRevision"])
        response = await self.http.post(f"{url}/batch", json=batch)
        self.assertEqual(response.status_code, 409, response.text)
        after = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json(), before.json())

    async def test_batch_unowned_cloud_member_leaves_all_edits_unapplied(self):
        url, before, batch = await self.batch_fixture()
        batch["edits"][1]["chatIds"].append("cloud-task:foreign-cloud")
        response = await self.http.post(f"{url}/batch", json=batch)
        self.assertEqual(response.status_code, 404, response.text)
        after = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json(), before)

    async def test_batch_retry_with_old_directory_revision_leaves_committed_state_unchanged(self):
        url, _, batch = await self.batch_fixture()
        first = await self.http.post(f"{url}/batch", json=batch)
        self.assertEqual(first.status_code, 200, first.text)
        before = await self.http.get(url, params={"includeEmpty": True})
        replay = await self.http.post(f"{url}/batch", json=batch)
        self.assertEqual(replay.status_code, 409, replay.text)
        after = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json(), before.json())

    async def test_concurrent_batches_cannot_move_the_same_cloud_member_into_disjoint_projects(self):
        url = "/api/v1/conversation-projects"
        for project in ("one", "two", "three", "four"):
            response = await self.http.put(
                f"{url}/project-{project}", json={"name": project, "revision": 0, "keepEmpty": True},
            )
            self.assertEqual(response.status_code, 200, response.text)
        snapshot = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(snapshot.status_code, 200, snapshot.text)
        revision = snapshot.json()["directoryRevision"]

        def move(destination, companion):
            return {
                "directoryRevision": revision,
                "edits": [
                    {"id": f"project-{destination}", "name": destination, "revision": 1,
                     "chatIds": ["cloud-task:one"], "keepEmpty": True},
                    {"id": f"project-{companion}", "name": "Paired update", "revision": 1, "keepEmpty": True},
                ],
            }

        first, second = await asyncio.gather(
            self.http.post(f"{url}/batch", json=move("one", "two"), headers={"device": "pc"}),
            self.http.post(f"{url}/batch", json=move("three", "four"), headers={"device": "phone"}),
        )
        self.assertCountEqual([first.status_code, second.status_code], [200, 409],
                              f"{first.text}\n{second.text}")
        readback = await self.http.get(url, params={"includeEmpty": True})
        self.assertEqual(readback.status_code, 200, readback.text)
        items = {item["id"]: item for item in readback.json()["items"]}
        won, won_companion, lost, lost_companion = (
            ("one", "two", "three", "four") if first.status_code == 200 else ("three", "four", "one", "two")
        )
        self.assertEqual(items[f"project-{won}"]["chatIds"], ["cloud-task:one"])
        self.assertEqual(items[f"project-{won_companion}"]["name"], "Paired update")
        self.assertEqual(items[f"project-{lost}"]["chatIds"], [])
        self.assertEqual(items[f"project-{lost_companion}"]["name"], lost_companion)

    async def test_empty_project_survives_cross_device_member_changes_until_explicit_removal(self):
        url = "/api/v1/conversation-projects?includeEmpty=true"
        created = await self.save({"name": "Phone", "revision": 0, "chatIds": [], "keepEmpty": True}, device="phone")
        self.assertEqual(created.status_code, 200, created.text)
        desktop = (await self.http.get(url)).json()
        self.assertTrue(desktop["supportsEmptyProjects"])
        self.assertEqual(desktop["items"], [created.json()])
        legacy = (await self.directory())[0]
        self.assertTrue(legacy["deleted"])
        self.assertEqual(legacy["name"], "")
        self.assertEqual((await self.http.get(url, headers={"owner": "bob"})).json()["items"], [])
        assigned = await self.save({"name": "Desktop", "revision": 1, "chatIds": ["task:one"], "keepEmpty": True})
        self.assertEqual(assigned.json()["chatIds"], ["cloud-task:one"])
        cleared = await self.save({"name": "Desktop", "revision": 2, "chatIds": [], "keepEmpty": True}, device="phone")
        self.assertFalse(cleared.json()["deleted"])
        self.assertEqual(cleared.json()["name"], "Desktop")
        self.assertEqual((await self.http.get(url)).json()["items"], [cleared.json()])
        stale = await self.save({"name": "Stale", "revision": 2, "deleted": True})
        self.assertEqual(stale.status_code, 409)
        removed = await self.save({"name": "Desktop", "revision": 3, "deleted": True})
        self.assertTrue(removed.json()["deleted"])
        self.assertEqual((await self.http.get(url)).json()["items"], [removed.json()])

    async def test_hidden_native_member_blocks_empty_project_tombstone(self):
        native_members = [{"client": "pc", "session": "native"}]
        await self.seed_legacy(native_members, share_empty=True)
        url = "/api/v1/conversation-projects"
        before = await self.http.get(url, params={"includeEmpty": True}, headers={"device": "phone"})
        self.assertEqual(before.status_code, 200, before.text)
        self.assertTrue(before.json()["supportsEmptyProjectWriteFence"])
        self.assertEqual(before.json()["items"], [
            {"id": "project-one", "name": "Legacy", "revision": 1, "deleted": False, "chatIds": []},
        ])

        denied = await self.http.put(f"{url}/project-one/empty",
                                     json={"name": "Delete", "revision": 1, "deleted": True},
                                     headers={"device": "phone"})
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(denied.json(), {"detail": "项目已在其他设备更新，请刷新后重试"})
        async with self.sessions() as session:
            row = await session.get(ConversationProject, ("alice", "project-one"))
            self.assertEqual((row.name, row.revision, row.deleted, row.share_empty), ("Legacy", 1, False, True))
            self.assertEqual(json.loads(row.members), native_members)

    async def test_empty_project_tombstone_fences_stale_draft_creation(self):
        url = "/api/v1/conversation-projects"
        removed = await self.http.put(f"{url}/project-one/empty", headers={"device": "phone"}, json={
            "name": "Removed locally", "revision": 0, "deleted": True, "chatIds": ["cloud-task:one"],
        })
        tombstone = {"id": "project-one", "name": "", "revision": 1, "deleted": True, "chatIds": []}
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertEqual(removed.json(), tombstone)

        stale = await self.save({"name": "Old draft", "revision": 0, "keepEmpty": True}, device="phone")
        self.assertEqual(stale.status_code, 409, stale.text)
        after = await self.http.get(url, params={"includeEmpty": True}, headers={"device": "phone"})
        self.assertEqual(after.status_code, 200, after.text)
        self.assertEqual(after.json()["items"], [tombstone])

    async def seed_legacy(self, members, *, share_empty=False):
        async with self.sessions() as session:
            session.add(ConversationProject(owner_user_id="alice", id="project-one", name="Legacy",
                                            revision=1, members=json.dumps(members), share_empty=share_empty))
            await session.commit()

    async def test_native_only_legacy_group_is_not_discovered_on_other_devices(self):
        await self.seed_legacy([{"client": "pc", "session": "native"}])
        self.assertEqual(await self.directory(device="phone"), [])
        self.assertEqual(await self.directory(), [])
        async with self.sessions() as session:
            row = await session.get(ConversationProject, ("alice", "project-one"))
            self.assertEqual(json.loads(row.members), [{"client": "pc", "session": "native"}])

    async def test_revision_conflicts_and_explicit_tombstones_do_not_overwrite(self):
        await self.save({"name": "Original", "revision": 0, "chatIds": ["cloud-task:one"]})
        conflict = await self.save({"name": "Stale", "revision": 0, "chatIds": ["cloud-task:one"]}, device="phone")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual((await self.directory())[0]["name"], "Original")
        deleted = await self.save({"name": "Original", "revision": 1, "deleted": True})
        self.assertTrue(deleted.json()["deleted"])
        self.assertEqual(deleted.json()["revision"], 2)
        self.assertEqual((await self.directory(device="phone"))[0]["revision"], 2)

    async def test_another_account_cannot_read_cloud_groups_or_publish_native_aliases(self):
        await self.save({"name": "Private", "revision": 0, "chatIds": ["cloud-task:one"]})
        self.assertEqual(await self.directory(owner="bob"), [])
        for native in ("native", "account:private", "member:eyJjbGllbnQiOiJwYyJ9"):
            response = await self.save({"name": "Other", "revision": 0, "chatIds": [native]}, owner="bob")
            self.assertEqual(response.status_code, 422)
        self.assertEqual(await self.directory(owner="bob"), [])

    async def test_hidden_legacy_members_survive_cloud_membership_edits_without_leaking(self):
        old = {"client": "pc", "session": "native"}
        await self.seed_legacy([old, {"client": "", "session": "cloud-task:one"}])
        phone = (await self.directory(device="phone"))[0]
        self.assertEqual(phone["chatIds"], ["cloud-task:one"])
        changed = await self.save({"name": "Project", "revision": 1,
                                   "chatIds": ["task:task-two"]}, device="phone")
        self.assertEqual(changed.status_code, 200, changed.text)
        self.assertEqual(changed.json()["chatIds"], ["cloud-task:task-two"])
        async with self.sessions() as session:
            row = await session.get(ConversationProject, ("alice", "project-one"))
            self.assertEqual(json.loads(row.members), [{"client": "", "session": "cloud-task:task-two"}, old])
        self.assertEqual((await self.directory())[0]["chatIds"], ["cloud-task:task-two"])
        removed = await self.save({"name": "Project", "revision": 2, "chatIds": []}, device="phone")
        self.assertEqual(removed.status_code, 200)
        tombstone = (await self.directory(device="phone"))[0]
        self.assertTrue(tombstone["deleted"])
        self.assertEqual(tombstone["name"], "")
        self.assertEqual(tombstone["chatIds"], [])
        async with self.sessions() as session:
            row = await session.get(ConversationProject, ("alice", "project-one"))
            self.assertEqual(json.loads(row.members), [old])

    async def test_empty_native_and_forged_cloud_groups_cannot_be_published(self):
        for chat_ids, status in (([], 422), (["native"], 422), (["task:local-task"], 404),
                                 (["cloud-task:local-task"], 404), (["cloud-task:foreign-cloud"], 404),
                                 (["cloud-task:missing"], 404)):
            with self.subTest(chat_ids=chat_ids):
                response = await self.save({"name": "Private", "revision": 0, "chatIds": chat_ids})
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(await self.directory(), [])

    async def test_only_committed_owned_handoffs_join_shared_cloud_projects(self):
        async with self.sessions() as session:
            for identity, phase, owner in (("committed", "committed", "alice"),
                                           ("prepared", "prepared", "alice"),
                                           ("forged-owner", "committed", "bob")):
                session.add(Task(id=identity, owner_client_id="pc", origin="conversation-handoff"))
                session.add(ConversationHandoff(id=identity, task_id=identity, owner_client_id="pc",
                    owner_user_id=owner, transfer_id=identity, phase=phase))
            session.add(Task(id="missing-handoff", owner_client_id="pc", origin="conversation-handoff"))
            await session.commit()
        for identity in ("prepared", "forged-owner", "missing-handoff"):
            response = await self.save({"name": "Project", "revision": 0,
                                        "chatIds": ["cloud-task:" + identity]})
            self.assertEqual(response.status_code, 404)
        response = await self.save({"name": "Project", "revision": 0,
                                    "chatIds": ["cloud-task:committed"]})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.directory(device="phone"))[0]["chatIds"], ["cloud-task:committed"])
