"""Read the Linux boot identity used to expire reboot recommendations."""

from __future__ import annotations

from pathlib import Path

_BOOT_ID_PATH = Path("/proc/sys/kernel/random/boot_id")


def current_boot_id() -> str | None:
    """Return this boot's kernel ID, or None when the kernel does not expose it."""
    try:
        boot_id = _BOOT_ID_PATH.read_text(encoding="ascii").strip()
    except OSError:
        return None
    return boot_id or None
