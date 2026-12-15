"""Chats an app opens in the owner's sidebar: ``crew.chat`` on ``POST /v1/conversations``,
and ``POST /v1/conversations/{conversation_id}/archive``.

A conversation an app's grant creates with ``crew.chat`` is also one chat in the
owner's dashboard. The chat is a slot of its own, opened when the conversation is
made, under the key ``resp-g-c-<conversation hex>`` (``crew_api_work_chat_terms``). It
belongs to the grant: its ``app`` is the grant's claim, so every tool call in it waits
for the owner as in any turn of a grant, whoever typed the message. Its row in the
sidebar carries the app's name (``crew_chat_app`` on the slot and its metadata line).

* Who: an app credential whose grant holds ``chats:write`` (403 ``insufficient_scope``
  otherwise) while the ``installed_app_crew_api`` feature preview is on. With the
  preview off, ``crew.chat`` is ignored as any unknown key is, and the answer carries
  no ``crew.chat``. The machine owner has the dashboard and is answered 400.
* ``crew.chat`` holds ``title`` (at most 80 characters), ``folder`` (a name, at most
  100) and ``tags`` (names in the owner's tag list). The folder is the one this grant
  made under that name, made when there is none; the owner's own folders are never
  used. A tag the owner's list does not hold, or that the owner's tag rules keep
  from an app, is 400 ``invalid_request``.
* Each turn of the conversation runs in that slot (``crew_api_responses``), one at a
  time: a turn while one runs, the owner's included, is 409 ``response_in_progress``.
  A turn after the owner closed the chat is 409 ``chat_closed``, after an archive 409
  ``chat_archived``, and one that names another Bot than the chat's last turn 409
  ``chat_bot_fixed``.
* Archive closes the slot as the tab's close button does (``close_slot``): the
  owner's History keeps the transcript. The conversation stays readable with
  ``crew.chat.state`` ``archived``. ``DELETE`` archives first.

Opening a chat is charged to the grant's session-create budget
(``create_rate_limit.SESSION_CREATE``): past it, 429 ``rate_limited``.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Final

from aiohttp import web

from kiro_crew.dashboard import crew_api_work_chat_terms as terms
from kiro_crew.dashboard.crew_api_app_turn import LOCAL_GRANT_APP_PREFIX, session_memory_mode
from kiro_crew.dashboard.crew_api_scopes import CREDENTIAL_KEY

logger = logging.getLogger(__name__)

#: A chat's ``state``: open in the sidebar, archived by its app, or closed by the owner.
OPEN: Final = "open"
ARCHIVED: Final = "archived"
CLOSED: Final = "closed"
_FIELDS: Final = frozenset({"slot", "title", "folder", "tags", "archived"})


class ChatRefused(Exception):
    """Why a chat is not opened, driven or archived: the status, code and message."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ChatAsk:
    """What ``crew.chat`` asked for, checked."""

    title: str
    folder: str
    tags: tuple[str, ...]


def _preview_on() -> bool:
    from kiro_crew import edition_locks
    from kiro_crew.apps.crew_api_grant import PREVIEW_NAME

    return bool(edition_locks.preview_on(PREVIEW_NAME))


def _text(given: Any, name: str, most: int) -> str:
    if given is None:
        return ""
    if not isinstance(given, str) or len(given.strip()) > most:
        raise ChatRefused(400, "invalid_request", f"crew.chat.{name} is a string of at most {most}")
    text = given.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        raise ChatRefused(400, "invalid_request", f"crew.chat.{name} holds a control character")
    return text


def asked(request: web.Request, body: dict[str, Any]) -> ChatAsk | None:
    """The chat *body* asks for, ``None`` when it asks for none or the preview is off.

    Raises :class:`ChatRefused` for a caller that may not open one and for a
    ``crew.chat`` of the wrong shape. Reads the live config.
    """
    crew = body.get("crew")
    if crew is None or (isinstance(crew, dict) and "chat" not in crew):
        return None
    if not _preview_on():
        return None
    if not isinstance(crew, dict) or not isinstance(crew["chat"], dict):
        raise ChatRefused(400, "invalid_request", "crew.chat must be an object")
    chat = crew["chat"]
    if set(chat) - {"title", "folder", "tags"}:
        raise ChatRefused(400, "invalid_request", "crew.chat holds title, folder and tags only")
    credential = request.get(CREDENTIAL_KEY)
    if credential is None:
        raise ChatRefused(
            400, "invalid_request", "crew.chat opens a chat for an app; the owner has the dashboard"
        )
    if not credential.allows(terms.SCOPE):
        raise ChatRefused(403, "insufficient_scope", f"needs {terms.SCOPE}")
    folder = _text(chat.get("folder"), "folder", terms.FOLDER_MAX)
    if folder.startswith(".") or "/" in folder or "\\" in folder:
        raise ChatRefused(400, "invalid_request", "crew.chat.folder is a name, not a path")
    tags = chat.get("tags", [])
    if not isinstance(tags, list) or not all(isinstance(tag, str) and tag.strip() for tag in tags):
        raise ChatRefused(400, "invalid_request", "crew.chat.tags is a list of tag names")
    return ChatAsk(
        title=_text(chat.get("title"), "title", terms.TITLE_MAX),
        folder=folder,
        tags=tuple(dict.fromkeys(tag.strip() for tag in tags)),
    )


def slot_key(conversation_id: str) -> str:
    return terms.SLOT_PREFIX + conversation_id.removeprefix("conv_")


def checked(raw: Any, conversation_id: str) -> bool:
    """Whether *raw* is a stored ``chat`` field of conversation *conversation_id*."""
    return (
        isinstance(raw, dict)
        and set(raw) == _FIELDS
        and raw["slot"] == slot_key(conversation_id)
        and isinstance(raw["title"], str)
        and isinstance(raw["folder"], str)
        and isinstance(raw["tags"], list)
        and all(isinstance(tag, str) for tag in raw["tags"])
        and isinstance(raw["archived"], bool)
    )


def record_of(ask: ChatAsk, conversation_id: str) -> dict[str, Any]:
    """The ``chat`` field a conversation record keeps of *ask*."""
    return {
        "slot": slot_key(conversation_id),
        "title": ask.title,
        "folder": ask.folder,
        "tags": list(ask.tags),
        "archived": False,
    }


def chat_state(chat: dict[str, Any], slots: Any) -> str:
    """:data:`ARCHIVED`, :data:`OPEN` while its slot is live, else :data:`CLOSED`."""
    if chat["archived"]:
        return ARCHIVED
    return OPEN if slots is not None and chat["slot"] in slots else CLOSED


def served(chat: dict[str, Any], slots: Any) -> dict[str, Any]:
    """The ``crew.chat`` of a Conversation."""
    return {
        "title": chat["title"],
        "folder": chat["folder"] or None,
        "tags": list(chat["tags"]),
        "state": chat_state(chat, slots),
    }


async def _folder_id(state: Any, name: str, claim: str) -> str:
    """The id of the top-level folder *claim* made under *name*, made when absent."""
    from kiro_crew.dashboard.chat_folders_records import FolderCapError, create_folder_record
    from kiro_crew.dashboard.folder_ownership import _folder_owner_app

    folded = name.casefold()
    for folder in state._folders:
        if (
            not folder.get("parent_id")
            and _folder_owner_app(folder) == claim
            and str(folder.get("name") or "").strip().casefold() == folded
        ):
            return str(folder["id"])
    # shortcut: two opens at once can each make the folder; look it up under the
    # folders lock if an app opens many chats in parallel.
    try:
        made = await create_folder_record(state, name=name, request_app=claim)
    except FolderCapError:
        raise ChatRefused(
            403, "folder_limit_reached", "the sidebar holds the most folders it can"
        ) from None
    return str(made["id"])


async def _tag_ids(state: Any, names: tuple[str, ...]) -> list[str]:
    """The ids of the owner's tags *names*, judged as an app's tag write is."""
    from kiro_crew.dashboard.chat_tag_grants import capture_grants_snapshot
    from kiro_crew.dashboard.chat_tags_policy import agent_slot_tags_refusal

    if not names:
        return []
    by_name = {str(tag.get("name") or "").lower(): tag.get("id") for tag in state._tags}
    ids: list[str] = []
    for name in names:
        tag_id = by_name.get(name.lower())
        if not isinstance(tag_id, str):
            raise ChatRefused(
                400,
                "invalid_request",
                "crew.chat.tags names a tag the owner's tag list does not hold",
            )
        ids.append(tag_id)
    snapshot = await asyncio.to_thread(capture_grants_snapshot)
    if agent_slot_tags_refusal(state, [], ids, snapshot) is not None:
        raise ChatRefused(
            400, "invalid_request", "the owner's tag rules keep a tag of crew.chat.tags from an app"
        )
    return ids


async def open_chat(request: web.Request, conversation_id: str, ask: ChatAsk) -> Any:
    """Open the slot of conversation *conversation_id*'s chat; the slot.

    Called before the conversation's record is written: a refusal leaves no slot.
    """
    from kiro_crew.dashboard import local_authorization
    from kiro_crew.dashboard.chat_persistence import save_slot_off_loop
    from kiro_crew.dashboard.create_rate_limit import SESSION_CREATE, allow_create
    from kiro_crew.dashboard.crew_api_responses import MAX_LIVE_SLOTS

    state = request.app["state"]
    credential = request[CREDENTIAL_KEY]
    claim = LOCAL_GRANT_APP_PREFIX + credential.grant_id
    if state.live_slot_count() >= MAX_LIVE_SLOTS:
        raise ChatRefused(429, "concurrency_limit", "too many sessions are live")
    if not allow_create(SESSION_CREATE, claim):
        raise ChatRefused(429, "rate_limited", "this app opened too many chats just now")
    try:
        authorization = local_authorization.gateway_local_authorization()
        grant = await asyncio.to_thread(authorization.grant, credential.grant_id)
        memory = await asyncio.to_thread(authorization.memory_setting, credential.grant_id)
    except Exception:  # noqa: BLE001 - no record text is kept
        raise ChatRefused(503, "instance_unavailable", "the grant record is unavailable") from None
    if grant is None:
        raise ChatRefused(403, "grant_paused", "the grant does not work now")
    folder_id = await _folder_id(state, ask.folder, claim) if ask.folder else ""
    tag_ids = await _tag_ids(state, ask.tags)
    key = slot_key(conversation_id)
    if state.get_slot(key) is not None:
        raise ChatRefused(500, "internal_error", "the chat could not be opened")
    slot = state.get_or_create_slot(key, app=claim, memory_mode=session_memory_mode(memory))
    setattr(slot, terms.LABEL_ATTR, {"id": credential.grant_id, "name": str(grant["client_name"])})
    if ask.title:
        slot.title = ask.title
        slot._titled = True
    slot.folder_id = folder_id
    slot.tags = tag_ids
    slot._dirty = True
    try:
        await save_slot_off_loop(state, slot, force=True)
    except Exception:  # noqa: BLE001 - the periodic flush retries a dirty slot
        logger.warning("Crew API chat %s was opened and not saved yet", key, exc_info=True)
    state.push_slots_update()
    return slot


def slot_for_turn(state: Any, chat: dict[str, Any], claim: str) -> Any:
    """The live slot a turn of *chat* runs in, or :class:`ChatRefused`."""
    if chat["archived"]:
        raise ChatRefused(409, "chat_archived", "the chat was archived")
    slot = state.get_slot(chat["slot"])
    if slot is None or getattr(slot, "_app", "") != claim or slot.is_closing:
        raise ChatRefused(409, "chat_closed", "the owner closed the chat")
    if slot.running or (slot.task is not None and not slot.task.done()):
        raise ChatRefused(409, "response_in_progress", "a turn is running in the chat")
    return slot


async def close(state: Any, chat: dict[str, Any], claim: str) -> None:
    """Close *chat*'s slot as the tab's close button does; nothing when it is gone.

    Raises :class:`ChatRefused` while a turn runs in it, the owner's included, and
    when the close did not commit.
    """
    from kiro_crew.dashboard.chat_handlers import close_slot

    slot = state.get_slot(chat["slot"])
    if slot is None or getattr(slot, "_app", "") != claim:
        return
    if slot.running or (slot.task is not None and not slot.task.done()):
        raise ChatRefused(409, "response_in_progress", "a turn is running in the chat")
    try:
        await close_slot(state, slot, slot.key)
    except Exception:  # noqa: BLE001 - the gateway put the slot back
        logger.warning("Crew API chat %s did not close", chat["slot"], exc_info=True)
        raise ChatRefused(503, "instance_unavailable", "the chat could not be closed") from None
