"""Server-management router for provider selection and power operations."""

import asyncio
import logging
from multiprocessing.managers import DictProxy

from aiogram import Router, F
from aiogram.types import Message, CallbackQuery

from ...exceptions import PowerActionUnconfirmed
from ...models import Server
from ...providers.base import BaseProvider
from ...storage import ServersRepository, SqliteStatisticsRepository
from ...providers.manager import ProviderManager
from ..filters import MainMenuButton
from ..i18n import _, localize_error, plural
from ..keyboards import (
    get_servers_management_keyboard,
    get_server_control_keyboard,
    get_confirmation_keyboard,
    get_provider_selection_keyboard,
)
from ..utils import (
    safe_edit_message,
    handle_telegram_errors,
    apply_shared_status,
    show_screen,
)
from ..utils.power import PowerReservation, finish_power_action, reserve_power_action
from ..utils.server_lookup import resolve_server
from ..utils.server_state import apply_server_status
from ...storage.service_checks_store import get_checks
from ..formatters import (
    format_provider_selection,
    format_servers_management_list,
    format_server_control_details,
    format_confirmation_message,
    format_operation_result,
)

logger = logging.getLogger(__name__)

# Create the router for server management
servers_router = Router(name="servers")

# Delay before returning to the control screen after a power operation (seconds)
OPERATION_RESULT_DELAY = 3


async def render_server_control(
    callback: CallbackQuery,
    server: Server,
    provider: BaseProvider | None,
    shared_state: DictProxy,
    stats_repo: SqliteStatisticsRepository | None = None,
    reservation: PowerReservation | None = None,
) -> None:
    """Use one control screen for opening, refreshing, and returning from an action."""
    power_status = None
    if provider is not None:
        try:
            api_server = await provider.get_server(server.id)
            if api_server:
                power_status = api_server.power_status
        except Exception as e:
            logger.warning(f"Failed to get server status from {server.effective_alias}: {e}")

    stats = None
    errors = None
    if stats_repo is not None:
        stats = await asyncio.to_thread(
            stats_repo.get_recent_statistics, server.id, server.effective_alias, hours=24
        )
        errors = await asyncio.to_thread(
            stats_repo.get_recent_errors, server.id, server.effective_alias, limit=5
        )

    if reservation is not None and not reservation.is_current(server.composite_key):
        return
    state = apply_server_status(server, shared_state)
    await safe_edit_message(
        callback,
        format_server_control_details(server, power_status, state, stats, errors),
        get_server_control_keyboard(
            server.composite_key,
            power_status,
            bool(provider and provider.supports_graceful_shutdown(server.id)),
            check_count=len(get_checks(server.composite_key)),
        ),
    )


async def _execute_power_action(
    callback: CallbackQuery,
    server: Server,
    provider: BaseProvider | None,
    action: str,
    *,
    loading_text: str,
    shared_state: DictProxy,
) -> None:
    """Settle an action before editing Telegram so display failures cannot repeat it."""
    if not provider:
        await callback.answer(
            _("srv.provider_unavailable", provider=server.effective_alias), show_alert=True
        )
        return
    if action == "shutdown" and not provider.supports_graceful_shutdown(server.id):
        await callback.answer(_("common.unknown_operation"), show_alert=True)
        return
    operation = {
        "start": provider.start_server,
        "stop": provider.stop_server,
        "reboot": provider.reboot_server,
        "shutdown": provider.shutdown_server,
    }.get(action)
    if operation is None:
        await callback.answer(_("common.unknown_operation"), show_alert=True)
        return

    key = server.composite_key
    reservation, remaining = reserve_power_action(key)
    if reservation is None:
        await callback.answer(plural("srv.cooldown_wait", remaining), show_alert=True)
        return

    keep_cooldown = False
    error = None
    try:
        await callback.answer(loading_text)
        if not reservation.is_current(key):
            return
        # Once dispatched, cancellation or an exception can leave the outcome
        # uncertain. Keep a cooldown unless the provider explicitly rejects it.
        keep_cooldown = True
        try:
            success = await operation(server.id)
            keep_cooldown = success
        except PowerActionUnconfirmed:
            logger.warning("Power action %s on %s is unconfirmed", action, key, exc_info=True)
            success = None
        except Exception as exc:
            logger.error(f"Failed to execute operation '{action}': {exc}", exc_info=True)
            success = False
            error = localize_error(exc)
    finally:
        finish_power_action(key, reservation, keep_cooldown)

    if not reservation.is_current(key):
        return
    apply_server_status(server, shared_state)
    text = format_operation_result(action, server.get_display_name(), success, error)
    await safe_edit_message(callback, text)
    if error is not None:
        return

    await asyncio.sleep(OPERATION_RESULT_DELAY)
    if reservation.is_current(key):
        await render_server_control(callback, server, provider, shared_state, reservation=reservation)


def _parse_confirm_action(callback_data: str, base_prefix: str) -> tuple[str | None, str | None]:
    """Extract the action and full prefix from confirmation callback_data.

    The stop, reboot, and shutdown operations are supported.

    Args:
        callback_data: Callback data of the form
            ``{base_prefix}{action}_...``.
        base_prefix: Base prefix ("server_confirm_" or "server_cancel_").

    Returns:
        A tuple of ``(action, prefix)``, or ``(None, None)`` for an unknown
        operation.
    """
    data = callback_data.removeprefix(base_prefix)
    for action in ("stop", "reboot", "shutdown"):
        if data.startswith(f"{action}_"):
            return action, f"{base_prefix}{action}_"
    return None, None


def _parse_alias_and_page(callback_data: str, prefix: str) -> tuple[str | None, int | None]:
    """Parse callback_data of the form ``{prefix}{alias}_{page}`` or ``{prefix}{page}``.

    An alias may contain underscores (e.g. hetzner_prod), so the last segment
    is treated as the page and everything before it as the alias.

    Args:
        callback_data: Callback data string.
        prefix: Prefix to strip.

    Returns:
        A tuple of ``(alias, page)``; page is None when the format is invalid.
    """
    suffix = callback_data.removeprefix(prefix)
    parts = suffix.rsplit("_", 1)  # Split from the right, at most once

    if len(parts) == 2 and parts[1].isdigit():
        return parts[0], int(parts[1])
    if len(parts) == 1 and parts[0].isdigit():
        return None, int(parts[0])
    return None, None


async def _render_servers_list(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    shared_state: DictProxy,
    provider_alias: str | None,
    page: int,
    answer_text: str,
) -> None:
    """Render the server list, optionally filtered by alias, into the message.

    Args:
        callback: Callback query that owns the message being edited.
        servers_repo: Server repository.
        shared_state: Shared worker state used to refresh server status.
        provider_alias: Alias to filter by, or None for all servers.
        page: Page number.
        answer_text: Text for the final callback.answer call.

    Returns:
        None.
    """
    all_servers = servers_repo.get_all()

    if provider_alias:
        servers = [s for s in all_servers if s.effective_alias == provider_alias]
    else:
        servers = all_servers

    apply_shared_status(servers, shared_state)

    text = format_servers_management_list(servers, page=page, provider_alias=provider_alias)
    await safe_edit_message(
        callback,
        text,
        get_servers_management_keyboard(servers, page=page, provider=provider_alias),
    )
    await callback.answer(answer_text)


@servers_router.message(MainMenuButton("menu.servers"))
async def cmd_servers(
    message: Message, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """
    Handle the servers reply-keyboard button.

    Sends the provider selection view through ``show_screen`` so it becomes
    this chat's single tracked live section screen. The user's tap message is
    not deleted.

    Args:
        message: Incoming message
        servers_repo: Servers repository
        shared_state: Shared server state

    Returns:
        None.
    """
    logger.info("Servers management command received")

    servers = servers_repo.get_all()
    apply_shared_status(servers, shared_state)

    text = format_provider_selection(servers)
    # Single live section screen: replaces this chat's previous one.
    await show_screen(message, text, get_provider_selection_keyboard(servers))


@servers_router.callback_query(F.data.startswith("provider_select_"))
@handle_telegram_errors
async def callback_provider_select(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Handle provider selection.

    Shows the list of servers for the selected provider (by alias).

    Args:
        callback: Callback query whose data contains the selected alias.
        servers_repo: Server repository.
        shared_state: Shared worker state used to refresh server status.

    Returns:
        None.
    """
    # Parse the alias from callback_data: "provider_select_hetzner_prod" -> "hetzner_prod"
    # NOTE: do NOT answer the callback here - Telegram honors only the FIRST answer,
    # so an early answer would suppress the "no servers" alert below.
    provider_alias = callback.data.removeprefix("provider_select_")

    logger.info(f"Provider alias selected: {provider_alias}")

    # Filter servers by provider_alias (effective_alias accounts for legacy entries without an alias)
    all_servers = servers_repo.get_all()
    servers = [s for s in all_servers if s.effective_alias == provider_alias]

    if not servers:
        await callback.answer(
            _("srv.no_servers_for_provider", provider=provider_alias), show_alert=True
        )
        return

    apply_shared_status(servers, shared_state)

    text = format_servers_management_list(servers, page=0, provider_alias=provider_alias)
    await safe_edit_message(
        callback,
        text,
        get_servers_management_keyboard(servers, page=0, provider=provider_alias),
    )
    await callback.answer()


@servers_router.callback_query(F.data.startswith("servers_page_"))
@handle_telegram_errors
async def callback_servers_page(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Handle pagination of the management server list.

    Supports the callback_data formats:
    - servers_page_{page} - all servers
    - servers_page_{alias}_{page} - servers of a provider (alias may contain _)

    Args:
        callback: Callback query whose data contains the requested page.
        servers_repo: Server repository.
        shared_state: Shared worker state used to refresh server status.

    Returns:
        None.
    """
    if callback.data == "servers_page_info":
        # This is the page-number button - ignore it
        await callback.answer()
        return

    provider_alias, page = _parse_alias_and_page(callback.data, "servers_page_")
    if page is None:
        await callback.answer(_("common.page_change_error"))
        return

    await _render_servers_list(callback, servers_repo, shared_state, provider_alias, page, "")


@servers_router.callback_query(F.data.startswith("servers_refresh_"))
@handle_telegram_errors
async def callback_servers_refresh(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Refresh the current management server-list page in place.

    Supports the callback_data formats:
    - servers_refresh_{page} - all servers
    - servers_refresh_{alias}_{page} - servers of a provider (alias may contain _)

    Args:
        callback: Callback query whose data contains the current page.
        servers_repo: Server repository.
        shared_state: Shared worker state used to refresh server status.

    Returns:
        None.
    """
    provider_alias, page = _parse_alias_and_page(callback.data, "servers_refresh_")
    if page is None:
        # Invalid format - show the first page of all servers
        provider_alias, page = None, 0

    await _render_servers_list(
        callback, servers_repo, shared_state, provider_alias, page, _("common.refreshed")
    )


@servers_router.callback_query(F.data.startswith("chk_back_"))
@handle_telegram_errors
async def callback_checks_back(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    provider_manager: ProviderManager,
    shared_state: DictProxy,
) -> None:
    """Return from the checks list to the server control screen.

    Args:
        callback: Callback query carrying the encoded server key.
        servers_repo: Server repository.
        provider_manager: Provider manager (for the live power status).
        shared_state: Live ping state for the control screen.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "chk_back_")
    if not server:
        return
    await callback.answer()
    await render_server_control(
        callback, server, provider_manager.get_provider(server.effective_alias), shared_state
    )


@servers_router.callback_query(F.data.startswith("server_control_"))
@handle_telegram_errors
async def callback_server_control(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    stats_repo: SqliteStatisticsRepository,
    provider_manager: ProviderManager,
    shared_state: DictProxy,
) -> None:
    """Show details and power controls for a single server.

    Fetches current info from the corresponding provider and shows details
    and control buttons.

    Args:
        callback: Callback query carrying an encoded server composite key.
        servers_repo: Server repository.
        stats_repo: Statistics repository.
        provider_manager: Cloud provider manager.
        shared_state: Shared worker state keyed by server composite key.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "server_control_")
    if not server:
        return

    # Show the loading indicator
    await callback.answer(_("srv.loading_data"))
    await render_server_control(
        callback, server, provider_manager.get_provider(server.effective_alias), shared_state, stats_repo
    )


@servers_router.callback_query(F.data.startswith("server_start_"))
@handle_telegram_errors
async def callback_server_start(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    provider_manager: ProviderManager,
    shared_state: DictProxy,
) -> None:
    """Start a server without an additional confirmation step.

    Start is treated as a non-critical operation, but still uses the shared
    cooldown and provider-resolution path for power actions.

    Args:
        callback: Callback query carrying an encoded server composite key.
        servers_repo: Server repository.
        shared_state: Live status for the server name.
        provider_manager: Cloud provider manager.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "server_start_")
    if not server:
        return
    provider = provider_manager.get_provider(server.effective_alias)

    await _execute_power_action(
        callback, server, provider, "start", loading_text=_("srv.starting"), shared_state=shared_state
    )


@servers_router.callback_query(F.data.startswith("server_stop_"))
@handle_telegram_errors
async def callback_server_stop_request(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Show the stop confirmation screen for a server.

    Args:
        callback: Callback query carrying an encoded server composite key.
        servers_repo: Server repository.
        shared_state: Live status for the server name.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "server_stop_")
    if not server:
        return
    apply_server_status(server, shared_state)

    text = format_confirmation_message("stop", server)
    await safe_edit_message(callback, text, get_confirmation_keyboard("stop", server.composite_key))

    await callback.answer()


@servers_router.callback_query(F.data.startswith("server_reboot_"))
@handle_telegram_errors
async def callback_server_reboot_request(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Show the reboot confirmation screen for a server.

    Args:
        callback: Callback query carrying an encoded server composite key.
        servers_repo: Server repository.
        shared_state: Live status for the server name.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "server_reboot_")
    if not server:
        return
    apply_server_status(server, shared_state)

    text = format_confirmation_message("reboot", server)
    await safe_edit_message(
        callback, text, get_confirmation_keyboard("reboot", server.composite_key)
    )

    await callback.answer()


@servers_router.callback_query(F.data.startswith("server_shutdown_"))
@handle_telegram_errors
async def callback_server_shutdown_request(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Show the graceful-shutdown confirmation screen for a server.

    Args:
        callback: Callback query carrying an encoded server composite key.
        servers_repo: Server repository.
        shared_state: Live status for the server name.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "server_shutdown_")
    if not server:
        return
    apply_server_status(server, shared_state)

    text = format_confirmation_message("shutdown", server)
    await safe_edit_message(
        callback, text, get_confirmation_keyboard("shutdown", server.composite_key)
    )

    await callback.answer()


@servers_router.callback_query(F.data.startswith("server_confirm_"))
@handle_telegram_errors
async def callback_server_confirm(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    provider_manager: ProviderManager,
    shared_state: DictProxy,
) -> None:
    """Confirm and execute a stop, reboot, or graceful-shutdown operation.

    Args:
        callback: Callback query carrying the operation and server key.
        servers_repo: Server repository.
        shared_state: Live status for the server name.
        provider_manager: Cloud provider manager.

    Returns:
        None.
    """
    # callback_data: server_confirm_{action}_{alias}:{server_id} or ..._#{hash}
    action, prefix = _parse_confirm_action(callback.data, "server_confirm_")
    if not action or not prefix:
        await callback.answer(_("common.unknown_operation"))
        return

    server = await resolve_server(callback, servers_repo, prefix)
    if not server:
        return
    provider = provider_manager.get_provider(server.effective_alias)

    loading_texts = {
        "stop": _("srv.stopping"),
        "reboot": _("srv.rebooting"),
        "shutdown": _("srv.shutting_down"),
    }
    loading_text = loading_texts.get(action, _("srv.performing_operation"))
    await _execute_power_action(
        callback, server, provider, action, loading_text=loading_text, shared_state=shared_state
    )


@servers_router.callback_query(F.data.startswith("server_cancel_"))
@handle_telegram_errors
async def callback_server_cancel(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    provider_manager: ProviderManager,
    shared_state: DictProxy,
) -> None:
    """Cancel a pending power-operation confirmation.

    Returns to the server control screen after acknowledging the cancellation.

    Args:
        callback: Callback query carrying the operation and server key.
        servers_repo: Server repository.
        provider_manager: Cloud provider manager.
        shared_state: Live ping state for the control screen.

    Returns:
        None.
    """
    # callback_data: server_cancel_{action}_{alias}:{server_id} or ..._#{hash}
    _action, prefix = _parse_confirm_action(callback.data, "server_cancel_")
    if not prefix:
        await callback.answer(_("common.unknown_operation"))
        return

    server = await resolve_server(callback, servers_repo, prefix)
    if not server:
        return

    # A previous confirmation may already have reached the provider.
    await callback.answer()
    await render_server_control(
        callback, server, provider_manager.get_provider(server.effective_alias), shared_state
    )


@servers_router.callback_query(F.data.startswith("server_refresh_"))
@handle_telegram_errors
async def callback_server_refresh(
    callback: CallbackQuery,
    servers_repo: ServersRepository,
    stats_repo: SqliteStatisticsRepository,
    provider_manager: ProviderManager,
    shared_state: DictProxy,
) -> None:
    """Refresh one server's provider data and monitoring statistics.

    Args:
        callback: Callback query carrying an encoded server composite key.
        servers_repo: Server repository.
        stats_repo: Statistics repository.
        provider_manager: Cloud provider manager.
        shared_state: Shared worker state keyed by server composite key.

    Returns:
        None.
    """
    server = await resolve_server(callback, servers_repo, "server_refresh_")
    if not server:
        return

    # Show the loading indicator
    await callback.answer(_("srv.refreshing_data"))
    await render_server_control(
        callback, server, provider_manager.get_provider(server.effective_alias), shared_state, stats_repo
    )


@servers_router.callback_query(F.data == "servers_back")
@handle_telegram_errors
async def callback_servers_back(
    callback: CallbackQuery, servers_repo: ServersRepository, shared_state: DictProxy
) -> None:
    """Return from the management server list to provider selection.

    Args:
        callback: Callback query from the back button.
        servers_repo: Server repository.
        shared_state: Shared worker state used to refresh server status.

    Returns:
        None.
    """
    servers = servers_repo.get_all()
    apply_shared_status(servers, shared_state)

    text = format_provider_selection(servers)
    await safe_edit_message(callback, text, get_provider_selection_keyboard(servers))

    await callback.answer()
