"""Factory functions for the Telegram bot and dispatcher."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from weakref import WeakValueDictionary

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramAPIError
from aiogram.fsm.storage.base import BaseEventIsolation, StorageKey
from aiogram.types import ErrorEvent

from ..config import Settings
from .middlewares import AdminCheckMiddleware, LanguageMiddleware
from .routers import (
    start_router,
    monitoring_router,
    servers_router,
    balance_router,
    settings_router,
    checks_router,
)

logger = logging.getLogger(__name__)


def create_bot(settings: Settings) -> Bot:
    """
    Create and configure a bot instance.

    Args:
        settings: Application settings

    Returns:
        Bot: Configured bot instance
    """
    bot = Bot(
        token=settings.TELEGRAM_BOT_TOKEN,
        default=DefaultBotProperties(
            parse_mode=ParseMode.HTML  # vestigial default; sends go via rich (utils/rich.py)
        ),
    )

    logger.info("Bot instance created")
    return bot


async def _on_unhandled_error(event: ErrorEvent) -> None:
    """
    Global fallback for exceptions not handled by a more specific handler.

    Backstops the entry-point message handlers (cmd_start / cmd_monitoring /
    cmd_servers / cmd_balance), which are NOT wrapped by handle_telegram_errors;
    without this, an exception there would surface only in aiogram's internal log
    and the user's tap would appear to do nothing.

    TelegramAPIError from a CALLBACK update is skipped: handle_telegram_errors
    already logs (and re-raises) those for the decorated callback handlers, so
    logging them here too would just duplicate the entry without the handler-name
    context. The message entry-point handlers are NOT decorated, so a
    TelegramAPIError from one of them (e.g. a failed message.answer inside
    show_screen) would otherwise vanish silently; those non-callback updates
    are logged here at WARNING.

    Args:
        event: The aiogram error event (carries .exception and .update).

    Returns:
        None.
    """
    if isinstance(event.exception, TelegramAPIError):
        if event.update.callback_query is None:
            logger.warning(f"TelegramAPIError in an unhandled message update: {event.exception}")
        return
    logger.error(
        f"Unhandled error while processing an update: {event.exception}",
        exc_info=event.exception,
    )


class _ChatIsolation(BaseEventIsolation):
    """Serialize each conversation before aiogram reads the wizard state.

    The FSM middleware also sees non-admin traffic. Retain a lock only while
    a handler or waiter is using it, so unrelated chats leave no lock behind.
    """

    def __init__(self) -> None:
        self._locks: WeakValueDictionary[StorageKey, asyncio.Lock] = WeakValueDictionary()

    @asynccontextmanager
    async def lock(self, key: StorageKey) -> AsyncIterator[None]:
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            yield

    async def close(self) -> None:
        self._locks.clear()


async def _leave_previous_prompt(handler, event, data):
    """Navigation in a settings or checks keyboard ends any earlier text input."""
    if data.get("raw_state") is not None:
        await data["state"].clear()
    return await handler(event, data)


def create_dispatcher(settings: Settings) -> Dispatcher:
    """
    Create and configure the dispatcher.

    Registers middleware and routers in the correct order:
    1. Middleware (MUST come BEFORE routers!)
    2. Routers

    FSM storage is the aiogram default in-memory backend (no ``storage=`` passed): the FSM
    flows are short-lived, admin-only input wizards (the custom balance-threshold input and
    the multi-step add-check wizard). Their partial state is intentionally transient — a bot
    restart mid-input loses a half-typed check or threshold harmlessly (the admin re-enters
    it; each prompt's Cancel/menu-tap exits cleanly). Persistent storage would only be
    warranted for multi-replica deployment, which this single-process bot is not.

    Args:
        settings: Application settings

    Returns:
        Dispatcher: Configured dispatcher
    """
    # Install aiogram's FSM selectively. Text filters need the state before
    # routing. Buttons need it only in routers that can change the prompt.
    # A slow provider call must not hold the conversation lock.
    dp = Dispatcher(disable_fsm=True, events_isolation=_ChatIsolation())
    dp.message.outer_middleware(dp.fsm)

    # CRITICAL: Middleware must be registered BEFORE routers!
    admin_ids = settings.get_admin_ids_list()
    logger.info(f"Registering AdminCheckMiddleware with {len(admin_ids)} admin(s)")

    # Create a single middleware instance
    admin_middleware = AdminCheckMiddleware(admin_ids)

    # Register for Message and CallbackQuery
    dp.message.middleware(admin_middleware)
    dp.callback_query.middleware(admin_middleware)

    # Language middleware AFTER admin: resolves the (admin) sender's UI language
    # into the context var + data dict so handlers/keyboards/formatters render in
    # that language. Non-admins are already blocked by AdminCheckMiddleware.
    language_middleware = LanguageMiddleware()
    dp.message.middleware(language_middleware)
    dp.callback_query.middleware(language_middleware)
    for router in (settings_router, checks_router):
        router.callback_query.middleware(dp.fsm)
        router.callback_query.middleware(_leave_previous_prompt)

    # Register routers
    logger.info("Registering routers...")
    dp.include_router(start_router)
    dp.include_router(settings_router)
    # Active check forms must see menu taps before the normal menu handlers.
    # The settings entry point above also clears any outstanding form.
    dp.include_router(checks_router)
    dp.include_router(monitoring_router)
    dp.include_router(servers_router)
    dp.include_router(balance_router)
    logger.info("Registered %d routers", len(dp.sub_routers))

    # Global fallback error handler (backstops the un-decorated entry-point handlers)
    dp.errors.register(_on_unhandled_error)

    logger.info("Dispatcher created and configured")
    return dp
