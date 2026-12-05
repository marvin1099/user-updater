from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from user_updater import cli, selfupdate
from user_updater.paths import AppPaths
from user_updater.selfupdate import InstallSource, SelfUpdateError


def _completed(command: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


class _Logger:
    def __init__(self) -> None:
        self.records: list[tuple[object, ...]] = []
        self.debug_records: list[tuple[object, ...]] = []

    def info(self, *args: object) -> None:
        self.records.append(args)

    def debug(self, *args: object) -> None:
        self.debug_records.append(args)

    def exception(self, *args: object) -> None:
        self.records.append(("exception", *args))


def _fake_git_run(monkeypatch, *, branch="main", old="old-commit", new="new-commit"):
    calls: list[list[str]] = []
    pulled = [False]

    def run(command: list[str], **kwargs: object):
        calls.append(command)
        if command[-2:] == ["--abbrev-ref", "HEAD"]:
            return _completed(command, stdout=f"{branch}\n")
        if command[0].endswith("uv"):
            return _completed(command, stdout="Installed packages\n")
        if "fetch" in command:
            return _completed(command)
        if "pull" in command:
            pulled[0] = True
            return _completed(command, stdout="Fast-forward\n")
        if command[-1] == "HEAD" and command[0] == "git":
            # current_commit reports the old revision until the pull happened.
            return _completed(command, stdout=f"{old if not pulled[0] else new}\n")
        return _completed(command, returncode=1, stderr="unexpected command")

    monkeypatch.setattr(selfupdate.subprocess, "run", run)
    return calls


def test_resolve_source_records_and_persists_a_new_source(monkeypatch, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    _fake_git_run(monkeypatch)
    home = tmp_path / "home"
    base_dir = tmp_path / "base"

    source = selfupdate.resolve_source(
        home,
        base_dir,
        system_mode=False,
        source_path=clone,
        branch=None,
    )

    assert source.scope == "user"
    assert source.path == clone.resolve()
    assert source.branch == "main"
    assert source.tool_dir == home / ".local/share/uv/tools"
    assert source.bin_dir == home / ".local/bin"
    receipt = selfupdate.receipt_path(base_dir)
    assert receipt.is_file()
    assert receipt.stat().st_mode & 0o777 == 0o600
    saved = json.loads(receipt.read_text(encoding="utf-8"))
    assert saved["branch"] == "main"

    # A later resolve without --source loads the recorded receipt.
    again = selfupdate.resolve_source(
        home, base_dir, system_mode=False, source_path=None, branch=None
    )
    assert again == source


def test_resolve_source_without_receipt_gives_guidance(tmp_path: Path) -> None:
    with pytest.raises(SelfUpdateError, match="--source"):
        selfupdate.resolve_source(
            tmp_path / "home",
            tmp_path / "base",
            system_mode=False,
            source_path=None,
            branch=None,
        )


def test_missing_recorded_source_is_reported_not_failed(tmp_path: Path) -> None:
    home = tmp_path / "home"
    base_dir = tmp_path / "base"
    selfupdate.save_receipt(
        selfupdate.receipt_path(base_dir),
        InstallSource(
            scope="user",
            path=tmp_path / "vanished",
            branch="main",
            tool_dir=tmp_path / "tools",
            bin_dir=tmp_path / "bin",
        ),
        private=True,
    )

    with pytest.raises(selfupdate.SourceMissingError, match="no longer exists"):
        selfupdate.resolve_source(
            home, base_dir, system_mode=False, source_path=None, branch=None
        )


def test_cli_self_update_treats_missing_source_as_skip(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli.Path, "home", lambda: home)
    selfupdate.save_receipt(
        selfupdate.receipt_path(paths.state.parent),
        InstallSource(
            scope="user",
            path=tmp_path / "vanished",
            branch="main",
            tool_dir=tmp_path / "tools",
            bin_dir=tmp_path / "bin",
        ),
        private=True,
    )

    assert cli._self_update(system_mode=False, source_path=None, branch=None) == 0
    assert any("self-update skipped" in str(record[0]) for record in logger.records)


def test_system_self_update_rejects_user_writable_clones(monkeypatch, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    clone.chmod(0o777)

    with pytest.raises(SelfUpdateError, match="root-owned"):
        selfupdate.require_trusted_clone(clone, system_mode=True)


def test_system_self_update_rejects_writable_nested_checkout_content(
    monkeypatch, tmp_path: Path
) -> None:
    clone = tmp_path / "clone"
    git_dir = clone / ".git"
    hook = git_dir / "hooks" / "post-checkout"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\n", encoding="utf-8")
    hook.chmod(0o777)
    _pretend_tree_is_root_owned(monkeypatch, clone)

    with pytest.raises(SelfUpdateError, match="writable"):
        selfupdate.resolve_source(
            tmp_path / "home",
            tmp_path / "base",
            system_mode=True,
            source_path=clone,
            branch="main",
        )


def test_system_self_update_rejects_a_replaceable_clone_parent(
    monkeypatch, tmp_path: Path
) -> None:
    parent = tmp_path / "writable-parent"
    clone = parent / "clone"
    (clone / ".git").mkdir(parents=True)
    parent.chmod(0o777)
    _pretend_tree_is_root_owned(monkeypatch, clone)

    with pytest.raises(SelfUpdateError, match="parent directory"):
        selfupdate.require_trusted_clone(clone, system_mode=True)


def test_system_self_update_revalidates_the_checkout_from_its_receipt(
    monkeypatch, tmp_path: Path
) -> None:
    clone = tmp_path / "clone"
    git_dir = clone / ".git"
    git_dir.mkdir(parents=True)
    source = InstallSource(
        scope="system",
        path=clone,
        branch="main",
        tool_dir=tmp_path / "tools",
        bin_dir=tmp_path / "bin",
    )
    base_dir = tmp_path / "base"
    selfupdate.save_receipt(selfupdate.receipt_path(base_dir), source, private=False)
    writable_hook = git_dir / "hooks" / "post-checkout"
    writable_hook.parent.mkdir()
    writable_hook.write_text("#!/bin/sh\n", encoding="utf-8")
    writable_hook.chmod(0o777)
    _pretend_tree_is_root_owned(monkeypatch, clone)

    with pytest.raises(SelfUpdateError, match="writable"):
        selfupdate.resolve_source(
            tmp_path / "home",
            base_dir,
            system_mode=True,
            source_path=None,
            branch=None,
        )


def test_user_self_update_rejects_foreign_owned_clones(monkeypatch, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    metadata = clone.stat()
    monkeypatch.setattr(selfupdate.os, "getuid", lambda: metadata.st_uid + 1)

    with pytest.raises(SelfUpdateError, match="owned by the current user"):
        selfupdate.require_trusted_clone(clone, system_mode=False)


def test_pull_latest_fetches_fast_forwards_and_reports_the_new_commit(
    monkeypatch, tmp_path: Path
) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    calls = _fake_git_run(monkeypatch)
    source = InstallSource(
        scope="user",
        path=clone,
        branch="main",
        tool_dir=tmp_path / "tools",
        bin_dir=tmp_path / "bin",
    )
    logs: list[str] = []

    commit = selfupdate.pull_latest(source, on_log=logs.append)

    assert commit == "new-commit"
    assert any("fetch" in command for command in calls)
    assert any("--ff-only" in " ".join(command) for command in calls)
    assert all(
        command[1:3] == ["-c", "core.hooksPath=/dev/null"]
        for command in calls
        if "fetch" in command or "pull" in command
    )


def test_reinstall_runs_uv_with_recorded_tool_dirs(monkeypatch, tmp_path: Path) -> None:
    observed: dict[str, object] = {}

    def run(command: list[str], **kwargs: object):
        observed["command"] = command
        observed["env"] = kwargs["env"]
        return _completed(command)

    monkeypatch.setattr(selfupdate.subprocess, "run", run)
    monkeypatch.setattr(selfupdate.shutil, "which", lambda name: f"/usr/bin/{name}")
    source = InstallSource(
        scope="user",
        path=tmp_path / "clone",
        branch="main",
        tool_dir=tmp_path / "tools",
        bin_dir=tmp_path / "bin",
    )
    logs: list[str] = []

    selfupdate.reinstall(source, on_log=logs.append)

    assert observed["command"] == [
        "/usr/bin/uv",
        "tool",
        "install",
        "--reinstall",
        str(tmp_path / "clone"),
    ]
    assert observed["env"]["UV_TOOL_DIR"] == str(tmp_path / "tools")
    assert observed["env"]["UV_TOOL_BIN_DIR"] == str(tmp_path / "bin")


def _self_update_paths(tmp_path: Path) -> AppPaths:
    return AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path / "state",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )


def _pretend_tree_is_root_owned(monkeypatch, root: Path) -> None:
    original_stat = Path.stat
    original_lstat = Path.lstat

    def as_root(path: Path, original, *args, **kwargs):
        metadata = original(path, *args, **kwargs)
        if path == root or root in path.parents or path in root.parents:
            return SimpleNamespace(st_mode=metadata.st_mode, st_uid=0)
        return metadata

    monkeypatch.setattr(
        Path,
        "stat",
        lambda path, *args, **kwargs: as_root(path, original_stat, *args, **kwargs),
    )
    monkeypatch.setattr(
        Path,
        "lstat",
        lambda path, *args, **kwargs: as_root(path, original_lstat, *args, **kwargs),
    )


def test_cli_self_update_records_source_updates_and_reinstalls(
    monkeypatch, tmp_path: Path
) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    recorded: list[str] = []

    def fake_refresh(source: InstallSource, on_log) -> None:
        recorded.append(source.bin_dir.name)
        on_log("Installed machine-wide service and all-user desktop autostart.")

    _fake_git_run(monkeypatch)
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(selfupdate, "refresh_integration", fake_refresh)
    monkeypatch.setattr(cli.Path, "home", lambda: home)

    assert cli._self_update(system_mode=False, source_path=str(clone), branch=None) == 0

    assert recorded == ["bin"]
    started = [
        record
        for record in logger.records
        if record[:2] == ("self-update started (scope=%s source=%s branch=%s).", "user")
    ]
    assert started


@pytest.mark.parametrize("failure_stage", ["reinstall", "refresh"])
def test_cli_self_update_retries_install_after_source_advanced(
    monkeypatch, tmp_path: Path, failure_stage: str
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    commits = iter(("old-commit", "new-commit"))
    pulled: list[str] = []
    reinstalled: list[str] = []
    refreshed: list[str] = []

    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli.Path, "home", lambda: home)
    monkeypatch.setattr(selfupdate, "current_commit", lambda _clone: next(commits))
    monkeypatch.setattr(
        selfupdate, "pull_latest", lambda _source, on_log: pulled.append("pull") or "new-commit"
    )

    def reinstall(_source: InstallSource, on_log) -> None:
        del on_log
        reinstalled.append("install")
        if failure_stage == "reinstall" and len(reinstalled) == 1:
            raise selfupdate.SelfUpdateError("simulated install failure")

    def refresh(_source: InstallSource, on_log) -> None:
        del on_log
        refreshed.append("refresh")
        if failure_stage == "refresh" and len(refreshed) == 1:
            raise selfupdate.SelfUpdateError("simulated integration refresh failure")

    monkeypatch.setattr(selfupdate, "reinstall", reinstall)
    monkeypatch.setattr(selfupdate, "refresh_integration", refresh)

    arguments = [
        "self-update",
        "--user",
        "--source",
        str(clone),
        "--branch",
        "main",
    ]
    assert cli.main(arguments) == 1
    assert selfupdate.pending_update_path(paths.state.parent).exists()

    assert cli.main(arguments) == 0

    assert pulled == ["pull"]
    assert reinstalled == ["install", "install"]
    assert refreshed == ["refresh"] * (1 if failure_stage == "reinstall" else 2)
    assert not selfupdate.pending_update_path(paths.state.parent).exists()


def test_cli_self_update_reports_missing_source(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    paths = _self_update_paths(tmp_path)
    logger = _Logger()

    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli.Path, "home", lambda: home)

    assert cli._self_update(system_mode=False, source_path=None, branch=None) == 1
    assert any("no recorded installation source" in str(record[-1]) for record in logger.records)


def test_cli_self_update_skips_reinstall_when_already_current(
    monkeypatch, tmp_path: Path
) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    reinstalled: list[bool] = []

    def fake_pull(_source, on_log) -> str:
        return "same-commit"

    def fake_commit(_clone) -> str:
        return "same-commit"

    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(selfupdate, "current_commit", fake_commit)
    monkeypatch.setattr(selfupdate, "pull_latest", fake_pull)
    monkeypatch.setattr(
        selfupdate,
        "reinstall",
        lambda *_args, **_kwargs: reinstalled.append(True),
    )
    monkeypatch.setattr(selfupdate, "detect_branch", lambda _clone: "main")
    monkeypatch.setattr(cli.Path, "home", lambda: home)

    assert cli._self_update(system_mode=False, source_path=str(clone), branch=None) == 0

    assert reinstalled == []
    assert any("no new commits" in str(record[-1]) for record in logger.records)


def _receipt(tmp_path: Path, *, source_name: str = "clone") -> InstallSource:
    return InstallSource(
        scope="user",
        path=tmp_path / source_name,
        branch="main",
        tool_dir=tmp_path / "tools",
        bin_dir=tmp_path / "bin",
    )


def test_auto_self_update_is_off_without_a_source_setting(monkeypatch, tmp_path: Path) -> None:
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    pulled: list[bool] = []
    monkeypatch.setattr(
        selfupdate, "pull_latest", lambda *_args, **_kwargs: pulled.append(True) or "new"
    )

    cli._auto_self_update(system_mode=False, logger=logger, source_setting=None)

    assert pulled == []
    assert any(
        "automatic self-update is off" in str(record) for record in logger.debug_records
    )


def test_auto_self_update_skips_when_the_source_path_is_missing(
    monkeypatch, tmp_path: Path
) -> None:
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    pulled: list[bool] = []
    monkeypatch.setattr(
        selfupdate, "pull_latest", lambda *_args, **_kwargs: pulled.append(True) or "new"
    )

    cli._auto_self_update(
        system_mode=False, logger=logger, source_setting=str(tmp_path / "vanished")
    )

    assert pulled == []
    assert any("does not exist" in str(record[-1]) for record in logger.records)


def test_auto_self_update_updates_reinstalls_and_restarts_the_tick(
    monkeypatch, tmp_path: Path
) -> None:
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    base_dir = paths.state.parent
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    _fake_git_run(monkeypatch)
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(selfupdate, "current_commit", lambda _clone: "old-commit")
    monkeypatch.setattr(selfupdate, "pull_latest", lambda _source, on_log: "new-commit")
    steps: list[str] = []
    monkeypatch.setattr(
        selfupdate, "reinstall", lambda _source, on_log: steps.append("reinstall")
    )
    monkeypatch.setattr(
        selfupdate, "refresh_integration", lambda _source, on_log: steps.append("refresh")
    )
    exec_calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(cli.os, "execve", lambda *args: exec_calls.append(args))

    cli._auto_self_update(system_mode=False, logger=logger, source_setting=str(clone))

    assert steps == ["reinstall", "refresh"]
    assert len(exec_calls) == 1
    assert exec_calls[0][1][-2:] == ["tick", "--user"]
    # The policy-set source is recorded so manual `self-update` reuses it.
    assert selfupdate.load_receipt(selfupdate.receipt_path(base_dir)) is not None
    assert any(
        "Automatic self-update completed" in str(record[0]) for record in logger.records
    )


def test_auto_self_update_survives_update_failures(monkeypatch, tmp_path: Path) -> None:
    paths = _self_update_paths(tmp_path)
    logger = _Logger()
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    _fake_git_run(monkeypatch)
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(selfupdate, "current_commit", lambda _clone: "old-commit")

    def failing_pull(_source, on_log) -> str:
        raise selfupdate.SelfUpdateError("git fetch failed")

    monkeypatch.setattr(selfupdate, "pull_latest", failing_pull)
    exec_calls: list[object] = []
    monkeypatch.setattr(cli.os, "execve", lambda *args: exec_calls.append(args))

    cli._auto_self_update(system_mode=False, logger=logger, source_setting=str(clone))

    assert exec_calls == []
    assert any("Automatic self-update skipped" in str(record[0]) for record in logger.records)


def test_auto_self_update_retries_a_pending_install_on_the_next_scheduled_check(
    monkeypatch, tmp_path: Path
) -> None:
    paths = _self_update_paths(tmp_path)
    home = tmp_path / "home"
    home.mkdir()
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    logger = _Logger()
    commits = iter(("old-commit", "new-commit"))
    pulled: list[str] = []
    reinstalled: list[str] = []
    refreshed: list[str] = []
    exec_calls: list[tuple[object, ...]] = []
    _fake_git_run(monkeypatch)
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli.Path, "home", lambda: home)
    monkeypatch.setattr(selfupdate, "current_commit", lambda _clone: next(commits))
    monkeypatch.setattr(
        selfupdate, "pull_latest", lambda _source, on_log: pulled.append("pull") or "new-commit"
    )

    def reinstall(_source: InstallSource, on_log) -> None:
        del on_log
        reinstalled.append("install")
        if len(reinstalled) == 1:
            raise selfupdate.SelfUpdateError("simulated install failure")

    monkeypatch.setattr(selfupdate, "reinstall", reinstall)
    monkeypatch.setattr(
        selfupdate,
        "refresh_integration",
        lambda _source, on_log: refreshed.append("refresh"),
    )
    monkeypatch.setattr(cli.os, "execve", lambda *args: exec_calls.append(args))

    cli._auto_self_update(system_mode=False, logger=logger, source_setting=str(clone))

    marker = selfupdate.pending_update_path(paths.state.parent)
    assert marker.exists()

    cli._auto_self_update(system_mode=False, logger=logger, source_setting=str(clone))

    assert pulled == ["pull"]
    assert reinstalled == ["install", "install"]
    assert refreshed == ["refresh"]
    assert not marker.exists()
    assert len(exec_calls) == 1
