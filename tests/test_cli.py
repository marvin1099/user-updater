from __future__ import annotations

import json
import os
import threading
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from user_updater import cli
from user_updater.coordinator import TickAction
from user_updater.history import RunHistoryStore, history_path_for_state
from user_updater.paths import AppPaths
from user_updater.policy import load_policy
from user_updater.requests import load_request, task_request_path
from user_updater.sessions import DesktopUser
from user_updater.state import StateStore, UpdateState
from user_updater.tool_preferences import UserToolPreferenceStore


class _Logger:
    def __init__(self) -> None:
        self.records: list[tuple[object, ...]] = []

    def info(self, *args: object) -> None:
        self.records.append(args)

    def debug(self, *_args: object) -> None:
        pass

    def exception(self, *args: object) -> None:
        self.records.append(("exception", *args))


def test_run_now_command_accepts_an_explicit_system_or_user_scope() -> None:
    parser = cli.build_parser()
    system_args = parser.parse_args(["run-now", "--system"])
    user_args = parser.parse_args(["run-now", "--user"])

    assert system_args.command == "run-now"
    assert system_args.system is True
    assert user_args.command == "run-now"
    assert user_args.user is True


def test_run_now_command_requires_an_explicit_scope() -> None:
    with pytest.raises(SystemExit):
        cli.build_parser().parse_args(["run-now"])


def test_run_user_tools_now_command_requires_system_scope() -> None:
    parser = cli.build_parser()

    args = parser.parse_args(["run-user-tools-now", "--system"])
    assert args.command == "run-user-tools-now"
    assert args.system is True

    with pytest.raises(SystemExit):
        parser.parse_args(["run-user-tools-now"])


def test_run_user_tools_now_command_dispatches_to_admin_worker(monkeypatch) -> None:
    observed: list[bool] = []
    monkeypatch.setattr(
        cli,
        "_run_user_tools_now",
        lambda system_mode: observed.append(system_mode) or 7,
    )

    assert cli.main(["run-user-tools-now", "--system"]) == 7
    assert observed == [True]


def test_schedule_prompt_command_requires_and_accepts_a_scope() -> None:
    parser = cli.build_parser()
    user_args = parser.parse_args(["schedule-prompt", "--user"])
    system_args = parser.parse_args(["schedule-prompt", "--system"])

    assert user_args.command == "schedule-prompt"
    assert user_args.user is True
    assert system_args.system is True
    with pytest.raises(SystemExit):
        parser.parse_args(["schedule-prompt"])


def test_system_schedule_prompt_uses_polkit_helper(monkeypatch, tmp_path: Path, capsys) -> None:
    executable = tmp_path / "bin" / "user-updater"
    checked: list[Path] = []
    observed: list[list[str]] = []
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "_executable_path", lambda: executable)
    monkeypatch.setattr(cli, "_require_trusted_system_install", checked.append)
    monkeypatch.setattr(
        cli.shutil,
        "which",
        lambda name: "/usr/bin/pkexec" if name == "pkexec" else None,
    )

    def run(command, **_kwargs):
        observed.append(command)
        return SimpleNamespace(returncode=0, stdout="Prompt scheduled.\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", run)

    result = cli.main(["schedule-prompt", "--system"])

    assert result == 0
    assert checked == [executable]
    assert observed == [
        [
            "/usr/bin/pkexec",
            str(executable.with_name("user-updater-admin")),
            "schedule-system-prompt",
        ]
    ]
    assert capsys.readouterr().out == "Prompt scheduled.\n"


def test_user_tick_runs_one_user_scheduler_check(monkeypatch) -> None:
    observed: list[bool] = []
    monkeypatch.setattr(cli, "_tick", lambda system_mode: observed.append(system_mode) or 7)

    assert cli.main(["tick", "--user"]) == 7
    assert observed == [False]


def test_user_run_now_uses_a_network_gated_personal_worker(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    user = DesktopUser("marvin", os.getuid(), os.getgid(), home, tmp_path / "runtime")
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    observed: dict[str, object] = {}

    class ImmediateService:
        def __init__(self, policy, state_store, workflow, **kwargs) -> None:
            observed["policy"] = policy
            observed["store"] = state_store
            observed["workflow"] = workflow
            observed["kwargs"] = kwargs
            self.state_store = state_store

        def run_now(self, *, message: str) -> TickAction:
            observed["message"] = message
            self.state_store.save(UpdateState(phase="succeeded", message=message))
            return TickAction.RUN

    monkeypatch.setattr(cli.os, "geteuid", lambda: 12345)
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "load_policy", lambda _path=None: load_policy())
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: _Logger())
    monkeypatch.setattr(cli, "_current_desktop_user", lambda: user)
    monkeypatch.setattr(cli, "UpdateService", ImmediateService)

    result = cli.main(["run-now", "--user"])

    workflow = observed["workflow"]
    kwargs = observed["kwargs"]
    assert result == 0
    assert observed["message"] == "You started personal-tool updates."
    assert workflow.policy.updates.run_system is False
    assert kwargs["task_id"] == "user-tools"
    assert kwargs["lock_file"].name == f"user-tools-{user.uid}.lock"
    assert kwargs["request_homes"]()[0].home == home
    assert kwargs["internet_gate"].stable_seconds == 60
    assert "You started personal-tool updates." in capsys.readouterr().out


def test_user_schedule_prompt_now_queues_a_prompt_not_an_update(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    user = DesktopUser("marvin", os.getuid(), os.getgid(), home, tmp_path / "runtime")
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    observed: dict[str, object] = {}
    policy = load_policy()
    policy = replace(
        policy,
        schedule=replace(policy.schedule, automatic_user_tools=False),
        updates=replace(policy.updates, run_user_tools=False),
    )

    class PromptService:
        def __init__(self, policy, state_store, workflow, **kwargs) -> None:
            observed["policy"] = policy
            observed["workflow"] = workflow
            observed["kwargs"] = kwargs

        def schedule_prompt_now(self) -> TickAction:
            return TickAction.WAITING_FOR_INTERNET

    monkeypatch.setattr(cli.os, "geteuid", lambda: 12345)
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "load_policy", lambda _path=None: policy)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: _Logger())
    monkeypatch.setattr(cli, "_current_desktop_user", lambda: user)
    monkeypatch.setattr(cli, "UpdateService", PromptService)

    result = cli.main(["schedule-prompt", "--user"])

    workflow = observed["workflow"]
    kwargs = observed["kwargs"]
    assert result == 0
    assert workflow.policy.updates.run_system is False
    assert workflow.policy.updates.run_user_tools is True
    assert workflow.policy.schedule.automatic_user_tools is False
    assert kwargs["task_id"] == "user-tools"
    assert kwargs["internet_gate"].stable_seconds == 60
    assert "after internet has been stable for 60 seconds" in capsys.readouterr().out


def test_system_and_per_user_jobs_are_independent_and_tick_in_parallel(
    monkeypatch, tmp_path: Path
) -> None:
    users = [
        DesktopUser("alice", 1001, 1001, tmp_path / "alice", tmp_path / "runtime-alice"),
        DesktopUser("bob", 1002, 1002, tmp_path / "bob", tmp_path / "runtime-bob"),
    ]
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "system" / "state.json",
        user_state_dir=tmp_path / "system" / "users",
        builder_home=tmp_path / "system" / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "requests" / "user-tools.json",
        log_file=tmp_path / "logs" / "updater.log",
    )
    barrier = threading.Barrier(3)
    observed: list[tuple[Path, Path | None]] = []
    private_store_settings: list[tuple[int, int | None, int | None, int, bool]] = []
    logger = _Logger()

    class ParallelService:
        def __init__(self, _policy, state_store, _workflow, **kwargs) -> None:
            self.state_store = state_store
            self.lock_file = kwargs["lock_file"]
            if state_store.path.parent == paths.user_state_dir:
                history_store = kwargs["history_store"]
                private_store_settings.append(
                    (
                        state_store.file_mode,
                        state_store.owner_uid,
                        state_store.owner_gid,
                        history_store.file_mode,
                        kwargs["log_output"],
                    )
                )

        def tick(self) -> TickAction:
            barrier.wait(timeout=5)
            observed.append((self.state_store.path, self.lock_file))
            return TickAction.NOT_DUE

    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "load_policy", lambda _path=None: load_policy())
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli, "_require_root", lambda _action: None)
    monkeypatch.setattr(cli, "detect_graphical_users", lambda: users)
    monkeypatch.setattr(cli, "UpdateService", ParallelService)

    assert cli._tick(system_mode=True) == 0
    assert len(observed) == 3
    assert len({state_path for state_path, _lock in observed}) == 3
    assert len({lock_path for _state_path, lock_path in observed}) == 3
    assert sorted(private_store_settings) == [
        (0o400, 1001, 1001, 0o400, False),
        (0o400, 1002, 1002, 0o400, False),
    ]
    assert logger.records == []


def test_corrupt_user_state_does_not_abort_other_scheduled_jobs(
    monkeypatch, tmp_path: Path
) -> None:
    paths = AppPaths(
        policy=tmp_path / "etc" / "project.yaml",
        state=tmp_path / "var" / "state.json",
        user_state_dir=tmp_path / "var" / "users",
        builder_home=tmp_path / "var" / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "requests" / "user-tools.json",
        log_file=tmp_path / "logs" / "updater.log",
    )
    paths.policy.parent.mkdir(parents=True)
    paths.policy.write_text("version: 1\nupdates:\n  run_user_tools: true\n", encoding="utf-8")
    paths.user_state_dir.mkdir(parents=True)
    corrupt_user = DesktopUser(
        "corrupt",
        os.getuid(),
        os.getgid(),
        tmp_path / "corrupt-home",
        tmp_path / "runtime-corrupt",
    )
    valid_user = DesktopUser(
        "valid",
        os.getuid() + 1,
        os.getgid() + 1,
        tmp_path / "valid-home",
        tmp_path / "runtime-valid",
    )
    corrupt_path = paths.user_state_dir / f"{corrupt_user.uid}.json"
    corrupt_path.write_text("{ invalid json", encoding="utf-8")
    logger = _Logger()
    ticked: list[Path] = []

    class RecordingService:
        def __init__(self, _policy, state_store, _workflow, **_kwargs) -> None:
            self.state_store = state_store

        def tick(self) -> TickAction:
            ticked.append(self.state_store.path)
            return TickAction.NOT_DUE

    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "_require_root", lambda _action: None)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli, "detect_graphical_users", lambda: [corrupt_user, valid_user])
    monkeypatch.setattr(cli, "UpdateService", RecordingService)

    result = cli.main(["tick", "--system"])

    assert ticked == [
        paths.state,
        paths.user_state_dir / f"{valid_user.uid}.json",
    ]
    assert result == 1
    assert any(
        record[0].startswith("Skipping %s") and record[1] == "user-tools:corrupt"
        for record in logger.records
    )


def test_tick_logs_status_when_a_task_state_changes(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "marvin"
    home.mkdir()
    user = DesktopUser("marvin", os.getuid(), os.getgid(), home, tmp_path / "runtime")
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    logger = _Logger()

    class PromptService:
        def __init__(self, _policy, state_store, _workflow, **_kwargs) -> None:
            self.state_store = state_store

        def tick(self) -> TickAction:
            self.state_store.save(
                UpdateState(
                    phase="awaiting_response",
                    run_id="prompt-run",
                    response_deadline=datetime.now().astimezone().isoformat(),
                    message="An update prompt was scheduled.",
                )
            )
            return TickAction.WAITING_FOR_RESPONSE

    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "load_policy", lambda _path=None: load_policy())
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli, "_current_desktop_user", lambda: user)
    monkeypatch.setattr(cli, "UpdateService", PromptService)

    assert cli._tick(system_mode=False) == 0

    assert len(logger.records) == 1
    assert logger.records[0][1:4] == (
        "user-tools:marvin",
        "waiting_for_response",
        "awaiting_response",
    )


@pytest.mark.parametrize(
    ("phase", "action", "returncode"),
    [
        ("awaiting_response", TickAction.RUN, 1),
        ("running", TickAction.RECOVERED_INTERRUPTED_RUN, None),
    ],
)
def test_tick_reports_a_failed_update_only_when_it_happens(
    monkeypatch, tmp_path: Path, phase: str, action: TickAction, returncode: int | None
) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    paths.policy.write_text("updates:\n  run_user_tools: false\n", encoding="utf-8")
    store = StateStore(paths.state)
    store.save(
        UpdateState(
            phase=phase,
            run_id="system-run",
            response_deadline="2000-01-01T00:00:00+00:00",
        )
    )
    logger = _Logger()
    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "_require_root", lambda _action: None)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli, "local_request_homes", lambda: [])
    monkeypatch.setattr(cli, "InternetStabilityGate", lambda **_kwargs: None)
    monkeypatch.setattr(
        cli.UpdateWorkflow, "run", lambda *_args, **_kwargs: SimpleNamespace(returncode=1)
    )

    assert cli.main(["tick", "--system"]) == 1
    failed_state = store.load()
    assert failed_state.phase == "failed"
    assert failed_state.returncode == returncode
    assert any(record[1:4] == ("system", action.value, "failed") for record in logger.records)

    assert cli.main(["tick", "--system"]) == 0
    assert store.load() == failed_state


def test_system_install_persists_the_canonical_executable_path(
    monkeypatch, tmp_path: Path
) -> None:
    target = tmp_path / "trusted" / "user-updater"
    target.parent.mkdir()
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    symlink = tmp_path / "user-updater"
    symlink.symlink_to(target)
    checked: list[Path] = []
    installed: list[Path] = []
    logger = _Logger()

    class Installer:
        def __init__(self, paths, *, on_log) -> None:
            installed.append(paths.executable)
            self.on_log = on_log

        def install(self) -> None:
            self.on_log("Wrote systemd timer unit user-updater.timer.")

    monkeypatch.setattr(cli, "_executable_path", lambda: symlink)
    monkeypatch.setattr(cli, "_require_root", lambda _action: None)
    monkeypatch.setattr(cli, "_require_trusted_system_install", checked.append)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: logger)
    monkeypatch.setattr(cli, "SystemInstaller", Installer)

    assert cli._install(system_mode=True) == 0

    assert checked == [target.resolve()]
    assert installed == [target.resolve()]
    assert logger.records == [
        ("%s installation started.", "system"),
        ("Wrote systemd timer unit user-updater.timer.",),
        ("%s installation completed.", "system"),
    ]


def test_user_install_logs_to_private_user_log(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "alice"
    home.mkdir()
    executable = home / ".local/bin/user-updater"
    logger = _Logger()
    configured: list[tuple[Path, dict[str, object]]] = []
    installed: list[object] = []

    class Installer:
        def __init__(self, paths, *, on_log) -> None:
            installed.append(paths)
            self.on_log = on_log

        def install(self) -> None:
            self.on_log("Enabled and started user systemd timer user-updater.timer.")

    def configure(log_file: Path, **kwargs: object) -> _Logger:
        configured.append((log_file, kwargs))
        return logger

    monkeypatch.setattr(cli.Path, "home", lambda: home)
    monkeypatch.setattr(cli, "_executable_path", lambda: executable)
    monkeypatch.setattr(cli, "configure_logging", configure)
    monkeypatch.setattr(cli, "UserInstaller", Installer)

    assert cli._install(system_mode=False) == 0

    assert configured == [
        (home / ".local/state/user-updater/updater.log", {"private": True})
    ]
    assert len(installed) == 1
    assert logger.records == [
        ("%s installation started.", "user"),
        ("Enabled and started user systemd timer user-updater.timer.",),
        ("%s installation completed.", "user"),
    ]


@pytest.mark.parametrize("system_mode", [False, True])
def test_uninstall_logs_action_for_each_scope(
    monkeypatch, tmp_path: Path, system_mode: bool
) -> None:
    home = tmp_path / "alice"
    home.mkdir()
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "system" / "state.json",
        user_state_dir=tmp_path / "system" / "users",
        builder_home=tmp_path / "system" / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "requests" / "user-tools.json",
        log_file=tmp_path / "logs" / "updater.log",
    )
    logger = _Logger()
    log_calls: list[tuple[tuple[object, ...], dict[str, object]]] = []
    uninstalled: list[bool] = []

    class Installer:
        def __init__(self, *_args, on_log, **_kwargs) -> None:
            self.on_log = on_log

        def uninstall(self, *, purge: bool) -> None:
            uninstalled.append(purge)
            self.on_log("Removed systemd timer unit user-updater.timer.")

    def configure(*args: object, **kwargs: object) -> _Logger:
        log_calls.append((args, kwargs))
        return logger

    monkeypatch.setattr(cli.Path, "home", lambda: home)
    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "_executable_path", lambda: home / ".local/bin/user-updater")
    monkeypatch.setattr(cli, "configure_logging", configure)
    if system_mode:
        monkeypatch.setattr(cli, "_require_root", lambda _action: None)
        monkeypatch.setattr(cli, "SystemInstaller", Installer)
    else:
        monkeypatch.setattr(cli, "UserInstaller", Installer)

    assert cli._uninstall(system_mode=system_mode, purge=True) == 0

    scope = "system" if system_mode else "user"
    assert uninstalled == [True]
    assert logger.records == [
        ("%s uninstallation started (purge=%s).", scope, True),
        ("Removed systemd timer unit user-updater.timer.",),
        ("%s uninstallation completed (purge=%s).", scope, True),
    ]
    if system_mode:
        assert log_calls == [((paths.log_file,), {})]
    else:
        assert log_calls == [
            ((home / ".local/state/user-updater/updater.log",), {"private": True})
        ]


def test_cli_applies_owner_tool_preferences_within_admin_allow_list(
    monkeypatch, tmp_path: Path
) -> None:
    home = tmp_path / "alice"
    home.mkdir()
    runtime = tmp_path / "runtime-alice"
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "system" / "state.json",
        user_state_dir=tmp_path / "system" / "users",
        builder_home=tmp_path / "system" / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "requests" / "user-tools.json",
        log_file=tmp_path / "logs" / "updater.log",
    )
    paths.policy.write_text(
        """
version: 1
updates:
  run_system: false
  run_user_tools: true
  user_tools: [flatpak, pipx]
""",
        encoding="utf-8",
    )
    preferences = UserToolPreferenceStore(
        home / ".config" / "user_updater" / "tool_preferences.json",
        owner_uid=os.getuid(),
    )
    preference_path = preferences.path
    preference_path.parent.mkdir(parents=True)
    # Simulate saved choices from before the administrator removed cargo.
    preference_path.write_text(
        json.dumps({"version": 1, "tools": ["flatpak", "cargo"], "custom_tools": False}),
        encoding="utf-8",
    )
    preference_path.chmod(0o600)
    user = DesktopUser("alice", os.getuid(), os.getgid(), home, runtime)
    observed: list[tuple[tuple[str, ...], bool]] = []

    class PreferenceService:
        def __init__(self, policy, *_args, **_kwargs) -> None:
            observed.append((policy.updates.user_tools, policy.updates.allow_custom_user_tools))

        def tick(self) -> TickAction:
            return TickAction.NOT_DUE

    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: _Logger())
    monkeypatch.setattr(cli, "_require_root", lambda _action: None)
    monkeypatch.setattr(cli, "detect_graphical_users", lambda: [user])
    monkeypatch.setattr(cli, "UpdateService", PreferenceService)

    result = cli._tick(system_mode=True)

    assert result == 0
    assert observed == [(("flatpak",), False)]


def test_admin_run_now_starts_personal_tool_updates_for_active_users(
    monkeypatch, tmp_path: Path
) -> None:
    users = [
        DesktopUser("alice", 1001, 1001, tmp_path / "alice", tmp_path / "runtime-alice"),
        DesktopUser("bob", 1002, 1002, tmp_path / "bob", tmp_path / "runtime-bob"),
    ]
    for user in users:
        user.home.mkdir()
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "system" / "state.json",
        user_state_dir=tmp_path / "system" / "users",
        builder_home=tmp_path / "system" / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "requests" / "user-tools.json",
        log_file=tmp_path / "logs" / "updater.log",
    )
    observed: list[tuple[Path, Path, bool, str]] = []

    class ImmediateService:
        def __init__(self, policy, state_store, workflow, **kwargs) -> None:
            self.policy = policy
            self.state_store = state_store
            self.workflow = workflow
            self.kwargs = kwargs

        def run_now(self) -> TickAction:
            user = next(user for user in users if str(user.uid) in self.state_store.path.name)
            observed.append(
                (
                    self.state_store.path,
                    self.kwargs["lock_file"],
                    self.workflow.policy.updates.run_system,
                    self.kwargs["task_id"],
                )
            )
            self.state_store.save(
                UpdateState(phase="succeeded", run_id=f"run-{user.uid}", message="Done.")
            )
            return TickAction.RUN

    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "load_policy", lambda _path=None: load_policy())
    monkeypatch.setattr(cli, "configure_logging", lambda *_args, **_kwargs: _Logger())
    monkeypatch.setattr(cli, "_require_root", lambda _action: None)
    monkeypatch.setattr(cli, "_executable_path", lambda: Path("/usr/local/bin/user-updater"))
    monkeypatch.setattr(cli, "_require_trusted_system_install", lambda _executable: None)
    monkeypatch.setattr(cli, "detect_graphical_users", lambda: users)
    monkeypatch.setattr(cli, "UpdateService", ImmediateService)

    assert cli._run_user_tools_now(system_mode=True) == 0
    assert len(observed) == 2
    assert len({state_path for state_path, *_ in observed}) == 2
    assert len({lock_path for _, lock_path, *_ in observed}) == 2
    assert all(not run_system and task_id == "user-tools" for _, _, run_system, task_id in observed)


def test_history_command_shows_recent_personal_tool_runs(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path,
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    RunHistoryStore(history_path_for_state(paths.state)).append(
        "user-tools",
        UpdateState(
            phase="failed",
            run_id="run-history",
            finished_at=datetime(2026, 11, 16, 12, 0, tzinfo=ZoneInfo("UTC")).isoformat(),
            returncode=1,
            message="Cargo update failed.",
        ),
    )
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    monkeypatch.setattr(cli, "system_paths", lambda: paths)

    result = cli.main(["history", "--user"])

    output = capsys.readouterr().out
    assert result == 0
    assert "user-tools" in output
    assert "failed" in output
    assert "Cargo update failed." in output


def test_logs_command_exports_private_user_log_without_overwriting(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    log_file = tmp_path / "updater.log"
    log_file.write_text("first\nsecond\n", encoding="utf-8")
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path,
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=log_file,
    )
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    exported = tmp_path / "exported.log"

    result = cli.main(["logs", "--user", "--output", str(exported)])

    assert result == 0
    assert exported.read_text(encoding="utf-8") == "first\nsecond\n"
    assert exported.stat().st_mode & 0o777 == 0o600
    assert "Exported" in capsys.readouterr().out

    assert cli.main(["logs", "--user", "--output", str(exported)]) == 1
    assert exported.read_text(encoding="utf-8") == "first\nsecond\n"


def test_user_retry_command_creates_only_a_retry_request_for_a_failed_run(
    monkeypatch, tmp_path: Path
) -> None:
    home = tmp_path / "alice"
    home.mkdir()
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "user-tools.json",
        user_state_dir=tmp_path,
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    paths.policy.write_text(
        "retry:\n  user_tools:\n    user_manual_attempts: 1\n", encoding="utf-8"
    )
    StateStore(paths.state).save(
        UpdateState(phase="failed", run_id="failed-user-run", returncode=1)
    )
    monkeypatch.setattr(cli, "user_paths", lambda: paths)
    managed_paths = AppPaths(
        policy=tmp_path / "system-policy.yaml",
        state=tmp_path / "managed-state.json",
        user_state_dir=tmp_path / "managed-users",
        builder_home=tmp_path / "managed-builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "managed-request.json",
        log_file=tmp_path / "managed-updater.log",
    )
    monkeypatch.setattr(cli, "system_paths", lambda: managed_paths)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(cli, "_tick", lambda system_mode: 0 if not system_mode else 1)

    result = cli.main(["retry", "--user"])

    request = load_request(
        task_request_path(home, "user-tools"),
        expected_uid=None,
        expected_run_id="failed-user-run",
    )
    assert result == 0
    assert request is not None
    assert request.action == "retry"
    assert task_request_path(home, "user-tools").stat().st_uid == cli.os.getuid()


def test_user_retry_targets_this_owners_system_managed_task_without_running_root_work(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    if os.getuid() == 0:
        pytest.skip("managed personal retries must be submitted by an unprivileged owner")
    home = tmp_path / "alice"
    home.mkdir()
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    paths.policy.write_text(
        "retry:\n  user_tools:\n    user_manual_attempts: 1\n", encoding="utf-8"
    )
    uid = cli.os.getuid()
    StateStore(paths.user_state_dir / f"{uid}.json").save(
        UpdateState(phase="failed", run_id="managed-failed-run", returncode=1)
    )
    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: home))
    monkeypatch.setattr(
        cli,
        "_tick",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("must not run as user")),
    )

    result = cli.main(["retry", "--user"])

    request_path = task_request_path(home, "user-tools")
    request = load_request(request_path, expected_uid=uid, expected_run_id="managed-failed-run")
    assert result == 0
    assert request is not None and request.action == "retry"
    assert "submitted to the system updater" in capsys.readouterr().out


def test_user_history_reads_only_the_callers_system_managed_history(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    paths.policy.write_text("managed system policy", encoding="utf-8")
    uid = cli.os.getuid()
    user_state = paths.user_state_dir / f"{uid}.json"
    RunHistoryStore(history_path_for_state(user_state)).append(
        "user-tools",
        UpdateState(
            phase="succeeded",
            run_id="managed-user-run",
            finished_at=datetime(2026, 11, 16, 12, 0, tzinfo=ZoneInfo("UTC")).isoformat(),
            message="Personal tools completed.",
        ),
    )
    monkeypatch.setattr(cli, "system_paths", lambda: paths)

    result = cli.main(["history", "--user"])

    output = capsys.readouterr().out
    assert result == 0
    assert "Personal tools/user-tools" in output
    assert "Personal tools completed." in output


def test_system_retry_uses_pkexec_instead_of_running_as_the_desktop_user(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "system-state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    paths.policy.write_text("retry:\n  system:\n    user_manual_attempts: 1\n", encoding="utf-8")
    StateStore(paths.state).save(
        UpdateState(phase="failed", run_id="failed-system-run", returncode=1)
    )
    executable_target = tmp_path / "trusted" / "user-updater"
    executable_target.parent.mkdir()
    executable_target.write_text("#!/bin/sh\n", encoding="utf-8")
    executable = tmp_path / "user-updater"
    executable.symlink_to(executable_target)
    observed: list[list[str]] = []
    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(cli, "_executable_path", lambda: executable)
    monkeypatch.setattr(cli, "_require_trusted_system_install", lambda _path: None)
    monkeypatch.setattr(
        cli.shutil,
        "which",
        lambda name: "/usr/bin/pkexec" if name == "pkexec" else None,
    )

    def run(command, **_kwargs):
        observed.append(command)
        return SimpleNamespace(returncode=0, stdout="Retry complete.\n", stderr="")

    monkeypatch.setattr(cli.subprocess, "run", run)

    result = cli.main(["retry", "--system"])

    assert result == 0
    assert observed == [["/usr/bin/pkexec", str(executable_target.resolve()), "system-retry"]]
    assert "Retry complete." in capsys.readouterr().out


def test_non_root_can_read_and_export_system_logs(monkeypatch, tmp_path: Path, capsys) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "root-only.log",
    )
    paths.log_file.write_text("machine-wide update log\n", encoding="utf-8")
    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli, "current_log_path", lambda _path: paths.log_file)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)

    result = cli.main(["logs", "--system"])

    assert result == 0
    assert "machine-wide update log" in capsys.readouterr().out

    exported = tmp_path / "system-log-export.txt"
    assert cli.main(["logs", "--system", "--output", str(exported)]) == 0
    assert exported.read_text(encoding="utf-8") == "machine-wide update log\n"


def test_system_status_does_not_print_machine_update_output_for_users(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    StateStore(paths.state).save(
        UpdateState(phase="failed", last_output=("secret package output",))
    )
    monkeypatch.setattr(cli, "system_paths", lambda: paths)
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)

    result = cli.main(["status", "--system"])

    assert result == 0
    assert "secret package output" not in capsys.readouterr().out


def test_system_status_does_not_treat_user_history_as_state(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    paths = AppPaths(
        policy=tmp_path / "project.yaml",
        state=tmp_path / "state.json",
        user_state_dir=tmp_path / "users",
        builder_home=tmp_path / "builders",
        sudoers=tmp_path / "sudoers",
        request=tmp_path / "request.json",
        log_file=tmp_path / "updater.log",
    )
    user_state_path = paths.user_state_dir / f"{os.getuid()}.json"
    state = UpdateState(phase="succeeded", message="Personal tools completed.")
    StateStore(user_state_path).save(state)
    RunHistoryStore(history_path_for_state(user_state_path)).append("user-tools", state)
    monkeypatch.setattr(cli, "system_paths", lambda: paths)

    result = cli.main(["status", "--system"])

    output = capsys.readouterr().out
    assert result == 0
    assert output.count("user-tool updates:") == 1
    assert "user-tool updates: succeeded" in output
    assert "unknown state field" not in output


def test_untrusted_system_install_error_shows_supported_uv_command() -> None:
    with pytest.raises(RuntimeError, match="UV_TOOL_DIR=/opt/user-updater/uv-tools"):
        cli._require_trusted_system_install(Path(__file__))
