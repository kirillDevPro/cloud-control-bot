"""Per-server power reservations shared by bot handlers and inventory cleanup."""

import math
import time
from dataclasses import dataclass

OPERATION_COOLDOWN = 30


@dataclass(slots=True)
class PowerReservation:
    """Block concurrent actions until completion, then briefly after success."""

    until: float | None = None

    def is_current(self, server_key: str) -> bool:
        """A removal invalidates the reservation even if the same key returns."""
        return _reservations.get(server_key) is self


# All three operations below run synchronously on the bot event loop.
_reservations: dict[str, PowerReservation] = {}


def reserve_power_action(server_key: str) -> tuple[PowerReservation | None, int]:
    """Reserve this server or return the number of seconds before retrying."""
    current = _reservations.get(server_key)
    if current is not None:
        if current.until is None:
            return None, OPERATION_COOLDOWN
        remaining = current.until - time.monotonic()
        if remaining > 0:
            return None, math.ceil(remaining)
    reservation = PowerReservation()
    _reservations[server_key] = reservation
    return reservation, 0


def finish_power_action(server_key: str, reservation: PowerReservation, keep: bool) -> None:
    """Do not restore or release a reservation that changed during an API call."""
    if not reservation.is_current(server_key):
        return
    # A rejected command is immediately retryable. Keep its identity so the
    # delayed return to the controls can detect an intervening operation.
    reservation.until = time.monotonic() + (OPERATION_COOLDOWN if keep else 0)


def clear_operation_cooldown(server_key: str) -> None:
    """Invalidate the current operation when a server leaves the fleet."""
    _reservations.pop(server_key, None)
