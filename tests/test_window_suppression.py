import os
import stat
from datetime import UTC, datetime
from pathlib import Path

import pytest

from user_updater.window_suppression import (
    WindowSuppressionError,
    WindowSuppressionStore,
)


def test_window_suppression_is_per_user_time_bounded_and_clearable(tmp_path: Path) -> None:
    store = WindowSuppressionStore(
        tmp_path / "state" / "window-suppression.json",
        owner_uid=os.getuid(),
    )
    assert store.load_until((1, 4, 24)) is None

    until = store.suppress_for(4, (1, 4, 24))

    loaded = store.load_until((1, 4, 24))
    assert loaded is not None
    assert 3 * 60 * 60 < (loaded - datetime.now(UTC)).total_seconds() <= 4 * 60 * 60
    assert abs((loaded - until).total_seconds()) < 1
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600

    # A policy change revokes an already-running period if its duration is no longer allowed.
    assert store.load_until((1, 2)) is None

    store.clear()
    assert store.load_until((1, 4, 24)) is None


def test_window_suppression_rejects_unapproved_durations(tmp_path: Path) -> None:
    store = WindowSuppressionStore(tmp_path / "window-suppression.json", owner_uid=os.getuid())

    with pytest.raises(WindowSuppressionError, match="administrator-allowed"):
        store.suppress_for(24, (1, 4))


def test_window_suppression_rejects_symlinked_preferences(tmp_path: Path) -> None:
    target = tmp_path / "target.json"
    target.write_text(
        '{"version":1,"duration_hours":1,"suppressed_until":4102444800}\n',
        encoding="utf-8",
    )
    link = tmp_path / "window-suppression.json"
    link.symlink_to(target)
    store = WindowSuppressionStore(link, owner_uid=os.getuid())

    with pytest.raises(WindowSuppressionError, match="cannot read"):
        store.load_until((1, 4, 24))
