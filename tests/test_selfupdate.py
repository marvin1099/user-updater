from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from user_updater import cli, selfupdate
from user_updater.paths import AppPaths
from user_updater.selfupdate import InstallSource, SelfUpdateError


def _completed(command: list[str], *, returncode: int = 0, stdout: str = "", stderr: str = ""):
    return subprocess.CompletedProcess(command, returncode, stdout, stderr)


class _Logger:
    def __init__(self) -> None:
        self.records: list[tuple[object, ...]] = []

    def info(self, *args: object) -> None:
        self.records.append(args)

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

    source = selfupdate.resolve_source(
        tmp_path / "home",
        system_mode=False,
        source_path=clone,
        branch=None,
    )

    assert source.scope == "user"
    assert source.path == clone.resolve()
    assert source.branch == "main"
    assert source.tool_dir == tmp_path / "home" / ".local/share/uv/tools"
    assert source.bin_dir == tmp_path / "home" / ".local/bin"
    receipt = selfupdate.receipt_path(tmp_path / "home", system_mode=False)
    assert receipt.is_file()
    assert receipt.stat().st_mode & 0o777 == 0o600
    saved = json.loads(receipt.read_text(encoding="utf-8"))
    assert saved["branch"] == "main"

    # A later resolve without --source loads the recorded receipt.
    again = selfupdate.resolve_source(
        tmp_path / "home", system_mode=False, source_path=None, branch=None
    )
    assert again == source


def test_resolve_source_without_receipt_gives_guidance(tmp_path: Path) -> None:
    with pytest.raises(SelfUpdateError, match="--source"):
        selfupdate.resolve_source(
            tmp_path / "home", system_mode=False, source_path=None, branch=None
        )


def test_system_self_update_rejects_user_writable_clones(monkeypatch, tmp_path: Path) -> None:
    clone = tmp_path / "clone"
    clone.mkdir()
    (clone / ".git").mkdir()
    clone.chmod(0o777)

    with pytest.raises(SelfUpdateError, match="root-owned"):
        selfupdate.require_trusted_clone(clone, system_mode=True)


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
