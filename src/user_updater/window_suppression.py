"""Per-user, time-limited suppression of automatic updater windows."""

from __future__ import annotations

import json
import os
import stat
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

_MAX_FILE_BYTES = 4096


class WindowSuppressionError(ValueError):
    """Raised when a user's window-suppression preference cannot be trusted or saved."""


class WindowSuppressionStore:
    """Persist one user's quiet period without changing update scheduling state."""

    def __init__(self, path: Path, *, owner_uid: int) -> None:
        self.path = Path(path)
        self.owner_uid = owner_uid

    def load_until(self, allowed_hours: tuple[int, ...]) -> datetime | None:
        allowed = _validate_allowed_hours(allowed_hours)
        try:
            flags = os.O_RDONLY | os.O_CLOEXEC
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            descriptor = os.open(self.path, flags)
            with os.fdopen(descriptor, "rb") as stream:
                metadata = os.fstat(stream.fileno())
                if (
                    not stat.S_ISREG(metadata.st_mode)
                    or metadata.st_uid != self.owner_uid
                    or metadata.st_nlink != 1
                    or metadata.st_mode & 0o077
                ):
                    raise WindowSuppressionError(
                        "window suppression must be a private, user-owned regular file"
                    )
                if metadata.st_size > _MAX_FILE_BYTES:
                    raise WindowSuppressionError("window suppression file is too large")
                content = stream.read(_MAX_FILE_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise WindowSuppressionError(
                f"cannot read window suppression {self.path}: {exc}"
            ) from exc

        if len(content) > _MAX_FILE_BYTES:
            raise WindowSuppressionError("window suppression file is too large")
        try:
            raw: Any = json.loads(content.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise WindowSuppressionError(f"invalid window suppression: {exc}") from exc
        if (
            not isinstance(raw, dict)
            or set(raw) != {"version", "duration_hours", "suppressed_until"}
            or type(raw.get("version")) is not int
            or raw["version"] != 1
        ):
            raise WindowSuppressionError("window suppression must contain version 1 fields")

        duration_hours = raw["duration_hours"]
        suppressed_until = raw["suppressed_until"]
        if duration_hours is None and suppressed_until is None:
            return None
        if type(duration_hours) is not int or duration_hours not in allowed:
            return None
        if type(suppressed_until) is not int or suppressed_until < 0:
            raise WindowSuppressionError("suppressed_until must be a non-negative timestamp")
        try:
            until = datetime.fromtimestamp(suppressed_until, UTC)
        except (OSError, OverflowError, ValueError) as exc:
            raise WindowSuppressionError("suppressed_until is outside the supported range") from exc
        remaining = until - datetime.now(UTC)
        if remaining <= timedelta(0):
            return None
        if remaining > timedelta(hours=duration_hours):
            return None
        return until

    def suppress_for(self, hours: int, allowed_hours: tuple[int, ...]) -> datetime:
        allowed = _validate_allowed_hours(allowed_hours)
        if type(hours) is not int or hours not in allowed:
            raise WindowSuppressionError("quiet time must match an administrator-allowed duration")
        if os.getuid() != self.owner_uid:
            raise WindowSuppressionError("only the owning user may suppress updater windows")
        until = datetime.now(UTC) + timedelta(hours=hours)
        self._write(duration_hours=hours, suppressed_until=int(until.timestamp()))
        return until

    def clear(self) -> None:
        if os.getuid() != self.owner_uid:
            raise WindowSuppressionError("only the owning user may re-engage updater windows")
        self._write(duration_hours=None, suppressed_until=None)

    def _write(self, *, duration_hours: int | None, suppressed_until: int | None) -> None:
        parent = self.path.parent
        temporary_path: Path | None = None
        try:
            parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if parent.is_symlink():
                raise WindowSuppressionError("window suppression directory must not be a symlink")
            directory = parent.stat()
            if not stat.S_ISDIR(directory.st_mode) or directory.st_uid != self.owner_uid:
                raise WindowSuppressionError(
                    "window suppression directory must be a user-owned directory"
                )
            os.chmod(parent, 0o700)
            if self.path.is_symlink():
                raise WindowSuppressionError("window suppression path must not be a symlink")

            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=parent,
                prefix=f".{self.path.name}.",
                delete=False,
            ) as stream:
                temporary_path = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                json.dump(
                    {
                        "version": 1,
                        "duration_hours": duration_hours,
                        "suppressed_until": suppressed_until,
                    },
                    stream,
                    separators=(",", ":"),
                )
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_path, self.path)
            directory_fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError as exc:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise WindowSuppressionError(
                f"cannot save window suppression {self.path}: {exc}"
            ) from exc


def _validate_allowed_hours(values: tuple[int, ...]) -> tuple[int, ...]:
    if (
        not isinstance(values, tuple)
        or not values
        or any(type(value) is not int or not 1 <= value <= 168 for value in values)
        or len(set(values)) != len(values)
    ):
        raise WindowSuppressionError("administrator quiet-time choices are invalid")
    return values
