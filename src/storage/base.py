"""Base repository for working with JSON files."""

import json
import logging
from pathlib import Path
from typing import Any, Generic, TypeVar

from ..exceptions import FileStorageError
from .json_files import backup_corrupt_file, write_json_atomic

# Generic type variable for typing repositories
T = TypeVar("T")

logger = logging.getLogger(__name__)


class BaseRepository(Generic[T]):
    """
    Base repository class for working with JSON files.

    Provides CRUD operations with automatic serialization/deserialization.
    """

    def __init__(self, file_path: Path):
        """
        Initialize the repository.

        Args:
            file_path: Path to the JSON file
        """
        self.file_path = file_path
        self._recovery_backup: Path | None = None
        self._ensure_file_exists()

    def _ensure_file_exists(self) -> None:
        """Create the file with empty data if it does not exist."""
        if not self.file_path.exists():
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            self._write_json(self._get_empty_data())

    def _get_empty_data(self) -> Any:
        """
        Return an empty data structure for initialization.

        Should be overridden in subclasses.

        Returns:
            Any: Empty structure (usually [] or {})
        """
        return []

    def _read_json(self) -> Any:
        """
        Read and parse the JSON file.

        On a JSON decode error, the corrupted file is backed up with a
        timestamp, reset to empty data, and the empty data is returned.

        Returns:
            Any: Parsed data

        Raises:
            FileStorageError: If the file cannot be read (OS/IO error)
        """
        try:
            with open(self.file_path, encoding="utf-8") as file:
                try:
                    data = json.load(file)
                except (ValueError, RecursionError) as exc:
                    logger.error("Invalid JSON in %s: %s", self.file_path, exc)
                else:
                    if isinstance(data, (list, dict)):
                        return data
                    logger.error("Unexpected JSON type in %s: %s", self.file_path, type(data))
            self._preserve_damaged_source()
            empty = self._get_empty_data()
            self._write_json(empty)
            return empty
        except OSError as exc:
            raise FileStorageError(f"Failed to read {self.file_path}: {exc}") from exc

    def _preserve_damaged_source(self) -> None:
        """Keep a single backup of each damaged input until replacement succeeds."""
        try:
            previous = self._recovery_backup
            if (previous is None or not previous.is_file()
                    or previous.read_bytes() != self.file_path.read_bytes()):
                self._recovery_backup = backup_corrupt_file(self.file_path, keep_source=True)
        except OSError as exc:
            raise FileStorageError(f"Cannot preserve {self.file_path}: {exc}") from exc

    def _write_json(self, data: Any) -> None:
        """Write atomically, retaining the repository's datetime serialization."""
        try:
            write_json_atomic(self.file_path, data, default=str)
            self._recovery_backup = None
        except (OSError, TypeError, ValueError, RecursionError) as exc:
            raise FileStorageError(f"Failed to write {self.file_path}: {exc}") from exc

    def load_all(self) -> list[dict[str, Any]]:
        """
        Load all data from the file.

        If the stored data is a dict, its values are returned as a list.

        Returns:
            List[Dict[str, Any]]: List of all records
        """
        data = self._read_json()
        return list(data.values()) if isinstance(data, dict) else data

    def save_all(self, data: list[dict[str, Any]]) -> None:
        """
        Save all data to the file.

        Args:
            data: List of records to save
        """
        self._write_json(data)
