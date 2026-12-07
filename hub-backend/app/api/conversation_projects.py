"""Revision-checked sidebar edits; omission never deletes a project."""
import json
import re
from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import and_, false, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ..account_conversation_models import ConversationProject, ConversationProjectOrder
from ..conversation_handoff_models import ConversationHandoff
from ..db import get_session
from ..deps import current_client, identity_only
from ..models import Client, Task
from .account_conversations import _owner
from .desktop_capabilities import is_desktop

router = APIRouter(prefix="/api/v1/conversation-projects", tags=["conversation-projects"])
_PROJECT_ID = re.compile(r"project-[\w-]{1,110}")


def _directory_revision(owner, items):
    rows = [[item["id"], item["revision"], item["deleted"], item["chatIds"]]
            for item in sorted(items, key=lambda item: item["id"])]
    return sha256(json.dumps([owner, rows], separators=(",", ":")).encode()).hexdigest()


async def _lock_project_writes(session, owner):
    # Serialize the directory check with every project edit, including single
    # edits from older clients and inserts into a previously empty directory.
    if session.get_bind().dialect.name == "postgresql":
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:owner, 847139))"),
            {"owner": owner},
        )
    else:
        # A write statement acquires SQLite's writer lock even with no matches.
        await session.execute(update(ConversationProject).where(false()).values(
            revision=ConversationProject.revision))

def _cloud_member(member, allowed):
    return str(member.get("session") or "") in allowed


async def _cloud_ids(session, owner, values):
    identities = {value.split(":", 1)[1] for value in values
                  if isinstance(value, str) and value.startswith(("task:", "cloud-task:"))}
    if not identities:
        return set()
    committed_handoff = select(ConversationHandoff.id).where(
        ConversationHandoff.task_id == Task.id, ConversationHandoff.owner_user_id == owner,
        ConversationHandoff.phase == "committed").exists()
    rows = await session.scalars(select(Task.id).where(Task.owner_user_id == owner,
        Task.id.in_(identities), or_(Task.origin == "cloud-conversation",
            and_(Task.origin == "conversation-handoff", committed_handoff))))
    return {"cloud-task:" + identity for identity in rows}


def _canonical(value, allowed):
    if not isinstance(value, str) or not value or len(value) > 512:
        raise HTTPException(422, "会话标识无效")
    if value.startswith("task:") or value.startswith("cloud-task:"):
        identity = "cloud-task:" + value.split(":", 1)[1]
        if identity not in allowed:
            raise HTTPException(404, "云端会话不存在或不属于当前账号")
        return {"client": "", "session": identity}
    raise HTTPException(422, "PC 本地会话不再同步到账号分组，请更新客户端")


def _json(row, allowed, include_empty=False):
    # Retained native members never become account-visible aliases or opaque IDs.
    ids = [member["session"] for member in json.loads(row.members) if _cloud_member(member, allowed)]
    visible_empty = include_empty and row.share_empty and not row.deleted
    # Older readers require an explicit tombstone to clear their last cloud
    # member. Omission would leave the old member on the desktop indefinitely.
    legacy_tombstone = row.share_empty and not ids and not include_empty
    return {"id": row.id, "name": row.name if ids or visible_empty else "", "revision": row.revision,
            "deleted": row.deleted or legacy_tombstone, "chatIds": list(dict.fromkeys(ids))}


def _visible(row, allowed):
    members = json.loads(row.members)
    return row.deleted or row.share_empty or any(_cloud_member(member, allowed) for member in members)


async def _items(session, owner, include_empty):
    rows = (await session.scalars(select(ConversationProject).where(
        ConversationProject.owner_user_id == owner).order_by(ConversationProject.id))).all()
    allowed = await _cloud_ids(session, owner,
        [member["session"] for row in rows for member in json.loads(row.members)])
    return [_json(row, allowed, include_empty) for row in rows if _visible(row, allowed)]


@router.get("")
@identity_only
async def list_projects(includeEmpty: bool = False, orderClientId: str = "",
                        client: Client = Depends(current_client), session: AsyncSession = Depends(get_session)):
    owner = _owner(client)
    items = await _items(session, owner, includeEmpty)
    if not includeEmpty:
        return {"items": items}
    # Identity-only device sessions omit platform. Resolve just this field for
    # the authenticated account before deciding whose layout to publish.
    device = client if hasattr(client, "platform") else (await session.execute(
        select(Client.platform).where(Client.id == client.id, Client.user_ref == owner)
    )).first()
    desktop = is_desktop(device)
    source = client.id if desktop else orderClientId
    query = select(ConversationProjectOrder, Client).join(
        Client, Client.id == ConversationProjectOrder.client_id).where(
        ConversationProjectOrder.owner_user_id == owner, Client.user_ref == owner, Client.auth_state == "active")
    if source:
        query = query.where(Client.id == source)
    orders = [order for order, device in (await session.execute(query)).all() if is_desktop(device)]
    # With several saved layouts, an unpaired phone must not adopt another computer's manual arrangement.
    order = orders[0] if len(orders) == 1 else None
    ranks = {identity: index for index, identity in enumerate(order.project_ids)} if order else {}
    items.sort(key=lambda item: ranks.get(item["id"], len(ranks)))
    result = {"items": items, "supportsEmptyProjects": True, "supportsEmptyProjectWriteFence": True,
              "directoryRevision": _directory_revision(owner, items)}
    if desktop:
        result["deviceProjectOrder"] = {"revision": order.revision if order else 0, "ids": list(ranks)}
    return result


@router.post("/sidebar-order")
async def save_order(data: dict = Body(...), client: Client = Depends(current_client),
                     session: AsyncSession = Depends(get_session)):
    owner = _owner(client)
    if not is_desktop(client) or client.auth_state != "active":
        raise HTTPException(403, "仅已登录电脑可同步本机项目顺序")
    ids, revision = data.get("ids"), data.get("revision")
    if (not isinstance(ids, list) or len(ids) > 5000 or type(revision) is not int or revision < 0
            or any(not isinstance(i, str) or not re.fullmatch(r"project-[\w-]{1,110}", i) for i in ids)
            or len(set(ids)) != len(ids)):
        raise HTTPException(422, "项目排序信息无效")
    visible = {row["id"] for row in await _items(session, owner, True) if not row["deleted"]}
    if not set(ids).issubset(visible):
        raise HTTPException(409, "项目已变化，请刷新后重试")
    # This metadata cannot grant visibility, change membership, or reorder another desktop.
    if revision:
        updated_revision = await session.scalar(update(ConversationProjectOrder).where(
            ConversationProjectOrder.owner_user_id == owner, ConversationProjectOrder.client_id == client.id,
            ConversationProjectOrder.revision == revision).values(revision=revision + 1, project_ids=ids)
            .returning(ConversationProjectOrder.revision))
        if updated_revision is None:
            raise HTTPException(409, "项目顺序已更新，请刷新后重试")
    else:
        session.add(ConversationProjectOrder(owner_user_id=owner, client_id=client.id, revision=1, project_ids=ids))
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(409, "项目顺序已更新，请刷新后重试")
    from ..services.client_domain_events import account_changed
    await account_changed(session, owner, "conversation-projects")
    return {"revision": revision + 1}

@router.put("/{project_id}")
async def save_project(project_id: str, data: dict = Body(...), client: Client = Depends(current_client),
                       session: AsyncSession = Depends(get_session)):
    return await _save_project(project_id, data, client, session)


@router.put("/{project_id}/empty")
async def save_empty_project(
    project_id: str,
    data: Annotated[dict, Body()],
    client: Annotated[Client, Depends(current_client)],
    session: Annotated[AsyncSession, Depends(get_session)],
):
    return await _save_project(project_id, {**data, "keepEmpty": True, "chatIds": []}, client, session,
                               require_empty_membership=True)


async def _save_project(project_id, data, client, session, *, require_empty_membership=False):
    owner = _owner(client)
    try:
        await _lock_project_writes(session, owner)
        result = await _stage_project(
            session, owner, project_id, data, require_empty_membership=require_empty_membership,
        )
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(409, "项目已在其他设备更新，请刷新后重试") from error
    from ..services.client_domain_events import account_changed
    await account_changed(session, owner, "conversation-projects")
    return result


@router.post("/batch")
async def save_projects(data: dict = Body(...), client: Client = Depends(current_client),
                        session: AsyncSession = Depends(get_session)):
    owner = _owner(client)
    revision, edits = data.get("directoryRevision"), data.get("edits")
    if (not isinstance(revision, str) or not re.fullmatch(r"[0-9a-f]{64}", revision)
            or not isinstance(edits, list) or not 1 <= len(edits) <= 5000
            or any(not isinstance(edit, dict) or not isinstance(edit.get("id"), str)
                   or not _PROJECT_ID.fullmatch(edit["id"]) for edit in edits)
            or len({edit["id"] for edit in edits}) != len(edits)):
        raise HTTPException(422, "项目批量编辑信息无效")
    try:
        await _lock_project_writes(session, owner)
        if revision != _directory_revision(owner, await _items(session, owner, True)):
            raise HTTPException(409, "项目已在其他设备更新，请刷新后重试")
        results = [await _stage_project(session, owner, edit["id"], edit) for edit in edits]
        await session.commit()
    except HTTPException:
        await session.rollback()
        raise
    except IntegrityError as error:
        await session.rollback()
        raise HTTPException(409, "项目已在其他设备更新，请刷新后重试") from error
    from ..services.client_domain_events import account_changed
    await account_changed(session, owner, "conversation-projects")
    return {"items": results}


async def _stage_project(session, owner, project_id, data, *, require_empty_membership=False):
    if not _PROJECT_ID.fullmatch(project_id):
        raise HTTPException(422, "项目标识无效")
    name = str(data.get("name") or "").strip()
    if not name or len(name) > 120:
        raise HTTPException(422, "项目名称需要1至120个字")
    revision = data.get("revision")
    if type(revision) is not int or revision < 0:
        raise HTTPException(422, "缺少项目版本")
    values = data.get("chatIds", [])
    if not isinstance(values, list) or len(values) > 1000:
        raise HTTPException(422, "项目会话数量无效")
    existing = await session.get(ConversationProject, (owner, project_id))
    existing_members = json.loads(existing.members) if existing else []
    if require_empty_membership and existing_members:
        raise HTTPException(409, "项目已在其他设备更新，请刷新后重试")
    allowed = await _cloud_ids(session, owner, values + [member["session"] for member in existing_members])
    members = []
    for value in values:
        member = _canonical(value, allowed)
        if member not in members:
            members.append(member)
    # Cloud membership edits cannot discard retained local history associations.
    if existing and "chatIds" not in data:
        members = existing_members
    else:
        members.extend(member for member in existing_members if not _cloud_member(member, allowed))
    has_cloud = any(_cloud_member(member, allowed) for member in members)
    had_cloud = any(_cloud_member(member, allowed) for member in existing_members)
    share_empty = data.get("keepEmpty") is True or bool(existing and existing.share_empty)
    if not has_cloud and not existing and not share_empty:
        raise HTTPException(422, "只有包含云端会话的分组才会同步")
    if existing and not existing.share_empty and not had_cloud and not has_cloud and not existing.deleted:
        raise HTTPException(404, "云端会话分组不存在")
    # Legacy cloud projections disappear with their final cloud member. An
    # explicitly shared project has a lifecycle independent of its membership.
    attrs = dict(name=name, revision=revision + 1, share_empty=share_empty,
                 deleted=data.get("deleted") is True or (not share_empty and not has_cloud),
                 members=json.dumps(members, ensure_ascii=False))
    if existing:
        result = await session.execute(update(ConversationProject).where(
            ConversationProject.owner_user_id == owner, ConversationProject.id == project_id,
            ConversationProject.revision == revision).values(**attrs))
        if result.rowcount != 1:
            raise HTTPException(409, "项目已在其他设备更新，请刷新后重试")
    else:
        if revision != 0:
            raise HTTPException(409, "项目版本已变化，请刷新后重试")
        session.add(ConversationProject(owner_user_id=owner, id=project_id, **attrs))
    return _json(ConversationProject(owner_user_id=owner, id=project_id, **attrs),
                 allowed, data.get("keepEmpty") is True)
