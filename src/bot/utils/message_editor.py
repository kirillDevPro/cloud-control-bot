"""Utilities for safely editing Telegram messages (rich-message path)."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from weakref import WeakValueDictionary

from aiogram.fsm.context import FSMContext

from aiogram.types import CallbackQuery, InaccessibleMessage, InlineKeyboardMarkup, Message, TelegramObject
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError, TelegramServerError

from .rich import edit_rich

logger = logging.getLogger(__name__)


@dataclass
class _Screen:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    requested: int = 0
    displayed: int = 0


@dataclass
class _Edit:
    screen: _Screen
    order: int
    state: FSMContext | None = None


# A screen lives only as long as it has pending handlers. A slow provider
# lookup runs outside the edit lock and can be superseded by newer navigation.
_screens: WeakValueDictionary[tuple[int, int], _Screen] = WeakValueDictionary()
_edit: ContextVar[_Edit | None] = ContextVar("screen_edit", default=None)


async def track_callback_edits(handler, event: TelegramObject, data):
    """Order callback edits by arrival, independently for each Telegram message."""
    if not isinstance(event, CallbackQuery) or not event.message:
        return await handler(event, data)
    key = (event.message.chat.id, event.message.message_id)
    screen = _screens.setdefault(key, _Screen())
    screen.requested += 1
    token = _edit.set(_Edit(screen, screen.requested))
    try:
        return await handler(event, data)
    finally:
        _edit.reset(token)


async def track_wizard_navigation(handler, event: TelegramObject, data):
    """Only retire a previous input prompt when its replacement is visible."""
    edit = _edit.get()
    if edit and edit.order < edit.screen.displayed:
        await answer_navigation(event)
        return None
    if edit and data.get("raw_state") is not None:
        edit.state = data["state"]
    return await handler(event, data)


async def answer_navigation(callback, text: str | None = None, *, show_alert: bool = False) -> bool:
    """An expired button acknowledgement does not prevent a screen refresh."""
    try:
        await callback.answer(text, show_alert=show_alert)
        return True
    except (TelegramNetworkError, TelegramServerError) as exc:
        logger.warning("Navigation acknowledgement unavailable: %s", exc)
    except TelegramBadRequest as exc:
        error = str(exc).lower()
        if not any(reason in error for reason in ("query is too old", "query id is invalid", "query_id_invalid")):
            raise
        logger.debug("Navigation acknowledgement expired")
    return False


async def replace_callback_menu(send: Callable[[], Awaitable[Message | None]]) -> bool:
    """Serialize a new reply menu with edits and retirement of the old picker."""
    edit = _edit.get()
    if edit is None:
        return await send() is not None
    async with edit.screen.lock:
        if edit.order < edit.screen.displayed or await send() is None:
            return False
        edit.screen.displayed = edit.order
        return True


async def safe_edit_message(
    callback: CallbackQuery,
    new_text: str,
    new_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """Show the requested screen unless a newer callback already replaced it."""
    edit = _edit.get()
    if edit is None:
        return await _show_message(callback, new_text, new_markup)
    async with edit.screen.lock:
        if edit.order < edit.screen.displayed:
            return False
        if not await _show_message(callback, new_text, new_markup):
            return False
        edit.screen.displayed = edit.order
        if edit.state is not None:
            await edit.state.clear()
            edit.state = None
        return True


async def _show_message(
    callback: CallbackQuery,
    new_text: str,
    new_markup: InlineKeyboardMarkup | None = None,
) -> bool:
    """
    Edit the callback's message to a new rich body, guarding harmless errors.

    The screen is replaced in place via the rich-message edit path
    (:func:`~src.bot.utils.rich.edit_rich`). Unlike the classic text path there is
    no cheap pre-edit content comparison: a received rich message stores its
    content in ``message.rich_message`` (parsed ``RichBlock`` structures), not in
    ``message.html_text``, so the new HTML cannot be compared against it
    reliably. The edit is therefore always attempted and Telegram's own "message
    is not modified" response is treated as a successful no-op, which
    yields the same result the old pre-check did — just one API round-trip later.

    Args:
        callback: The CallbackQuery whose message is edited.
        new_text: The new rich HTML body (newlines become ``<br>``).
        new_markup: The new inline keyboard (optional).

    Returns:
        bool: True if the requested screen is visible (including unchanged
            content). False if the message is inaccessible or missing.

    Raises:
        TelegramBadRequest: Re-raised for errors other than "message is not
            modified" / "message to edit not found".
    """
    # Make sure the message is accessible (a too-old message arrives as an
    # InaccessibleMessage, which cannot be edited).
    if not callback.message or isinstance(callback.message, InaccessibleMessage):
        logger.warning(f"Cannot edit inaccessible message (callback: {callback.data})")
        return False

    try:
        await edit_rich(callback.message, new_text, new_markup)
        return True

    except TelegramBadRequest as e:
        error_msg = str(e).lower()

        # Identical content/markup: Telegram rejects the edit — treat as a no-op.
        if "message is not modified" in error_msg:
            return True

        if "message to edit not found" in error_msg:
            logger.warning(f"Message to edit not found (callback: {callback.data})")
            return False

        # Other TelegramBadRequest errors (e.g. unsupported rich markup) - propagate.
        logger.error(f"Failed to edit message (callback: {callback.data}): {e}", exc_info=True)
        raise
