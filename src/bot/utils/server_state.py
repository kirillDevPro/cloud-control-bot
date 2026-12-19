"""Synchronization of server statuses from the monitoring shared_state.

Used by the bot routers (monitoring, servers) to project the current status
of the worker processes (the shared_state DictProxy) onto the Server models
before rendering. Previously this loop was copied ~9 times across the routers.
"""

import logging
from multiprocessing.managers import DictProxy

from ...models import Server, ServerStatus

logger = logging.getLogger(__name__)

# Mapping from the string status in shared_state to the ServerStatus enum
_STATUS_MAP = {
    "online": ServerStatus.ONLINE,
    "offline": ServerStatus.OFFLINE,
}


def _apply_reading(server: Server, state: dict) -> dict:
    """Suppress readings from a previous address while sync replaces the worker."""
    if not server.enabled or state.get("source_ip", server.ip) != server.ip:
        state = {}
    server.status = _STATUS_MAP.get(state.get("status"), ServerStatus.UNKNOWN)
    return state


def apply_server_status(server: Server, shared_state: DictProxy) -> dict:
    """Set a server's display status and return the same reading for its detail lines."""
    try:
        state = shared_state.get(server.composite_key, {})
    except (OSError, EOFError) as exc:
        logger.warning("Could not read worker state for %s: %s", server.composite_key, exc)
        state = {}
    return _apply_reading(server, state)


def apply_shared_status(servers: list[Server], shared_state: DictProxy) -> dict[str, dict]:
    """Refresh display copies from one IPC snapshot shared by text and keyboard."""
    if not servers:
        return {}
    try:
        snapshot = shared_state.copy()
    except (OSError, EOFError) as exc:
        logger.warning("Could not read worker states: %s", exc)
        snapshot = {}
    for server in servers:
        key = server.composite_key
        if not _apply_reading(server, snapshot.get(key, {})):
            snapshot.pop(key, None)
    return snapshot
