"""Completeness checks shared by HTTP provider inventories."""

from typing import Any

from ..exceptions import HetznerAPIError, VultrAPIError


class InventoryPages:
    """Accumulate distinct server IDs and reconcile counts across all pages."""

    def __init__(self, error: type[HetznerAPIError] | type[VultrAPIError]):
        self._error = error
        self._total: int | None = None
        self._items: dict[str, dict[str, Any]] = {}

    def add(self, items: list, total: int | None) -> None:
        """Check each page, retaining a reported total even if later pages omit it."""
        if total is not None:
            if type(total) is not int or total < 0:
                raise self._error("Invalid server count in pagination metadata")
            if self._total is not None and total != self._total:
                raise self._error("Server count changed during pagination")
            self._total = total

        for item in items:
            raw_id = item.get("id") if isinstance(item, dict) else None
            if type(raw_id) not in (int, str) or not str(raw_id).strip():
                raise self._error("Invalid server ID in inventory")
            server_id = str(raw_id)
            if server_id in self._items:
                raise self._error("Duplicate server ID in inventory")
            self._items[server_id] = item

    def finish(self) -> list[dict[str, Any]]:
        """Return the inventory only when its advertised size is consistent."""
        if self._total is not None and self._total != len(self._items):
            raise self._error(
                f"Incomplete server inventory: expected {self._total}, received {len(self._items)}"
            )
        return list(self._items.values())
