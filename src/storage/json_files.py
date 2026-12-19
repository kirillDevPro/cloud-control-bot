"""Common file operations for the bot's JSON repositories and settings stores."""

import json
import logging
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

logger = logging.getLogger(__name__)


def backup_corrupt_file(path: Path, *, keep_source: bool = False) -> Path:
    """Preserve each corrupt version independently, even within the same second."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = path.with_suffix(f".{stamp}_{uuid4().hex}.backup")
    if keep_source:
        # A partial recovery must leave the input in place if replacement fails.
        fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(fd, "wb") as target, path.open("rb") as source:
                shutil.copyfileobj(source, target)
        except OSError:
            backup.unlink(missing_ok=True)
            raise
    else:
        path.rename(backup)
    logger.warning("Preserved corrupt file at %s", backup)
    return backup


def read_settings_object(path: Path) -> dict[str, Any] | None:
    """Read a settings object. None blocks writes until a later read succeeds."""
    try:
        with open(path, encoding="utf-8") as file:
            data = json.load(file)
        if isinstance(data, dict):
            return data
        logger.error("Expected a JSON object in %s, got %s", path, type(data).__name__)
    except FileNotFoundError:
        return {}
    except OSError as exc:
        logger.error("Cannot read %s: %s", path, exc)
        return None
    except (ValueError, RecursionError) as exc:
        # Includes invalid UTF-8, invalid JSON and oversized integer literals.
        logger.error("Invalid JSON in %s: %s", path, exc)

    try:
        backup_corrupt_file(path)
    except OSError as exc:
        logger.error("Cannot back up %s, refusing to overwrite it: %s", path, exc)
        return None
    return {}


def write_json_atomic(path: Path, data: Any, *, default=None) -> None:
    """Replace the target only after complete serialization in its own directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}_", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, ensure_ascii=False, indent=2, allow_nan=False, default=default)
        os.replace(temp_path, path)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            logger.warning("Could not remove temporary file %s", temp_path)
        raise


def save_settings_object(path: Path, data: dict) -> bool:
    """Persist a snapshot and report failures to the caller without ending the bot."""
    try:
        write_json_atomic(path, data)
        return True
    except (OSError, ValueError, TypeError, RecursionError) as exc:
        logger.error("Cannot persist settings to %s: %s", path, exc)
        return False
