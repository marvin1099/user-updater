"""Command-line interface for install, status, desktop, and scheduled worker."""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import pwd
import shutil
import subprocess
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from .accounts import BuilderAccountManager
from .coordinator import TickAction
from .history import HistoryError, RunHistoryStore, RunRecord, history_path_for_state
from .installer import InstallPaths, SystemInstaller, UserInstaller, UserInstallPaths
from .internet import InternetStabilityGate
from .logging_config import (
    configure_logging,
    configure_user_output_logging,
    current_log_path,
)
from .paths import system_paths, user_paths
from .policy import PolicyError, consume_test_outcome, load_policy, write_policy
from .requests import UserRequest, save_request, task_request_path
from .service import RequestHome, UpdateService, local_request_homes
from .sessions import DesktopUser, detect_graphical_users
from .state import StateError, StateStore
from .tool_preferences import ToolPreferenceError, UserToolPreferenceStore
from .workflow import UpdateWorkflow


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="user-updater",
        description="Admin-managed scheduled updates with per-user response windows.",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    install = commands.add_parser("install", help="Install for all users or only this user")
    _add_scope(install)

    uninstall = commands.add_parser("uninstall", help="Remove service integration")
    _add_scope(uninstall)
    uninstall.add_argument(
        "--purge", action="store_true", help="Also remove policy and local state"
    )

    tick = commands.add_parser("tick", help="Run one scheduler check (normally called by systemd)")
    _add_scope(tick)

    gui = commands.add_parser("gui", help="Start the desktop status client")
    _add_scope(gui)

    status = commands.add_parser("status", help="Show the most recent update state")
    _add_scope(status)

    retry = commands.add_parser("retry", help="Manually retry a failed update")
    _add_scope(retry)
    commands.add_parser("system-retry", help=argparse.SUPPRESS)

    run_now = commands.add_parser("run-now", help="Start a fresh update immediately")
    run_now_scope = run_now.add_mutually_exclusive_group(required=True)
    run_now_scope.add_argument(
        "--system",
        action="store_true",
        help="Run machine-wide updates (administrator authorization required)",
    )
    run_now_scope.add_argument(
        "--user",
        action="store_true",
        help="Run only this account's personal-tool updates",
    )

    run_user_tools_now = commands.add_parser(
        "run-user-tools-now",
        help="Run personal-tool updates for all active users immediately",
    )
    run_user_tools_now.add_argument(
        "--system",
        action="store_true",
        required=True,
        help="Use the administrator-managed installation (root required)",
    )

    prompt_now = commands.add_parser(
        "schedule-prompt",
        help="Schedule an update prompt immediately",
    )
    prompt_scope = prompt_now.add_mutually_exclusive_group(required=True)
    prompt_scope.add_argument(
        "--system",
        action="store_true",
        help="Schedule a machine-wide update prompt (administrator authorization required)",
    )
    prompt_scope.add_argument(
        "--user",
        action="store_true",
        help="Schedule a prompt for this account's personal-tool updates",
    )

    self_update = commands.add_parser(
        "self-update",
        help="Update the installed updater from its recorded git source",
    )
    _add_scope(self_update)
    self_update.add_argument(
        "--source",
        metavar="PATH",
        help="Local git clone to install from (recorded for future self-updates)",
    )
    self_update.add_argument(
        "--branch",
        help="Branch to track (defaults to the clone's current branch)",
    )

    history = commands.add_parser("history", help="Show recent update run summaries")
    _add_scope(history)
    history.add_argument("--limit", type=int, default=10, help="Number of recent runs (1-20)")

    logs = commands.add_parser("logs", help="Inspect or export updater logs")
    _add_scope(logs)
    logs.add_argument("--lines", type=int, default=200, help="Number of lines to print (1-10000)")
    logs.add_argument("--output", type=Path, help="Export the current log to a new file")

    commands.add_parser("demo", help="Preview the Qt windows with a simulated update")
    commands.add_parser("doctor", help="Check runtime dependencies without changing the system")
    policy = commands.add_parser("validate-policy", help="Validate an administrator YAML policy")
    policy.add_argument("path", nargs="?", type=Path)
    commands.add_parser("admin-auth-check", help="Authenticate the administrator settings action")
    commands.add_parser("admin-policy-write", help="Internal administrator policy writer")
    return parser


def _add_scope(parser: argparse.ArgumentParser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--system", action="store_true", help="Use machine-wide admin-managed mode")
    scope.add_argument("--user", action="store_true", help="Use only the current user's tools")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    system_mode = _system_mode(args)

    try:
        if args.command == "install":
            return _install(system_mode)
        if args.command == "uninstall":
            return _uninstall(system_mode, args.purge)
        if args.command == "tick":
            return _tick(system_mode)
        if args.command == "gui":
            from .gui.app import run_gui

            return run_gui(system_mode)
        if args.command == "status":
            return _status(system_mode)
        if args.command == "retry":
            return _retry(system_mode)
        if args.command == "system-retry":
            _require_root("a machine-wide retry")
            return _retry(system_mode=True)
        if args.command == "run-now":
            if args.system:
                return _run_system_now(system_mode)
            return _run_current_user_now(system_mode)
        if args.command == "run-user-tools-now":
            return _run_user_tools_now(system_mode)
        if args.command == "schedule-prompt":
            if args.system:
                return _schedule_system_prompt()
            return _schedule_current_user_prompt(system_mode)
        if args.command == "self-update":
            return _self_update(system_mode, args.source, args.branch)
        if args.command == "history":
            return _history(system_mode, args.limit)
        if args.command == "logs":
            return _logs(system_mode, args.lines, args.output)
        if args.command == "demo":
            from .gui.demo import run_demo

            return run_demo()
        if args.command == "doctor":
            return _doctor()
        if args.command == "validate-policy":
            loaded = load_policy(args.path)
            print(
                f"Policy valid: system updates {', '.join(loaded.schedule.days)} at "
                f"{loaded.schedule.time} (response window "
                f"{loaded.schedule.response_minutes} minutes); personal tools "
                f"{', '.join(loaded.schedule.user_tools_days)} at "
                f"{loaded.schedule.user_tools_time} (response window "
                f"{loaded.schedule.user_tools_response_minutes} minutes)."
            )
            return 0
        if args.command == "admin-auth-check":
            _require_root("administrator settings")
            return 0
        if args.command == "admin-policy-write":
            _require_root("administrator policy update")
            return _write_admin_policy()
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip() if isinstance(exc.stderr, str) else ""
        print(
            f"user-updater: command failed with status {exc.returncode}"
            + (f": {detail}" if detail else ""),
            file=sys.stderr,
        )
        return 1
    except (OSError, RuntimeError, ValueError, PolicyError) as exc:
        print(f"user-updater: {exc}", file=sys.stderr)
        return 1

    parser.error("unknown command")
    return 2


def _system_mode(args: argparse.Namespace) -> bool:
    if getattr(args, "system", False):
        return True
    if getattr(args, "user", False):
        return False
    return os.geteuid() == 0


def _install(system_mode: bool) -> int:
    executable = _executable_path()
    if system_mode:
        _require_root("machine-wide installation")
        executable = executable.resolve()
        _require_trusted_system_install(executable)
        logger = configure_logging(system_paths().log_file)
        scope = "system"
        installer = SystemInstaller(InstallPaths(executable=executable), on_log=logger.info)
    else:
        home = Path.home()
        user_paths = UserInstallPaths(home=home, executable=executable)
        logger = configure_logging(user_paths.state_dir / "updater.log", private=True)
        scope = "user"
        installer = UserInstaller(user_paths, on_log=logger.info)

    logger.info("%s installation started.", scope)
    try:
        installer.install()
    except Exception:
        logger.exception("%s installation failed.", scope)
        raise

    logger.info("%s installation completed.", scope)
    if system_mode:
        print("Installed machine-wide service and all-user desktop autostart.")
    else:
        print("Installed user-scoped timer and desktop autostart (no system updates).")
    return 0


def _uninstall(system_mode: bool, purge: bool) -> int:
    if system_mode:
        _require_root("machine-wide uninstall")
        logger = configure_logging(system_paths().log_file)
        scope = "system"
        installer = SystemInstaller(on_log=logger.info)
    else:
        user_paths = UserInstallPaths(Path.home(), _executable_path())
        logger = configure_logging(user_paths.state_dir / "updater.log", private=True)
        scope = "user"
        installer = UserInstaller(user_paths, on_log=logger.info)

    logger.info("%s uninstallation started (purge=%s).", scope, purge)
    try:
        installer.uninstall(purge=purge)
    except Exception:
        logger.exception("%s uninstallation failed (purge=%s).", scope, purge)
        raise

    logger.info("%s uninstallation completed (purge=%s).", scope, purge)
    print(
        "Updater integration removed."
        if not purge
        else "Updater integration and local data removed."
    )
    return 0


def _self_update(system_mode: bool, source_path: str | None, branch: str | None) -> int:
    from .selfupdate import (
        SelfUpdateError,
        SourceMissingError,
        clear_pending_update,
        current_commit,
        has_pending_update,
        pull_latest,
        record_pending_update,
        refresh_integration,
        reinstall,
        resolve_source,
    )

    paths = system_paths() if system_mode else user_paths()
    if system_mode:
        _require_root("self-update")
    home = Path.home()
    scope = "system" if system_mode else "user"
    logger = configure_logging(paths.log_file, private=not system_mode)
    try:
        source = resolve_source(
            home,
            paths.state.parent,
            system_mode=system_mode,
            source_path=source_path,
            branch=branch,
        )
    except SourceMissingError as exc:
        # A vanished source is a skip, not a failure; nothing can be updated.
        logger.info("self-update skipped: %s", exc)
        print(f"user-updater: {exc}")
        return 0
    except SelfUpdateError as exc:
        logger.info("self-update rejected: %s", exc)
        print(f"user-updater: {exc}", file=sys.stderr)
        return 1

    logger.info(
        "self-update started (scope=%s source=%s branch=%s).",
        scope,
        source.path,
        source.branch,
    )
    try:
        previous_commit = current_commit(source.path)
        if has_pending_update(paths.state.parent):
            new_commit = previous_commit
            logger.info(
                "Retrying the pending self-update installation at %s.",
                new_commit[:12],
            )
        else:
            new_commit = pull_latest(source, on_log=logger.info)
            if new_commit == previous_commit:
                logger.info("self-update found no new commits; nothing to reinstall.")
                print(f"Already up to date at {new_commit[:12]}.")
                return 0
            record_pending_update(
                paths.state.parent,
                new_commit,
                private=not system_mode,
            )
        logger.info(
            "Reinstalling from %s (%s -> %s).",
            source.path,
            previous_commit[:12],
            new_commit[:12],
        )
        reinstall(source, on_log=logger.info)
        refresh_integration(source, on_log=logger.info)
        clear_pending_update(paths.state.parent)
    except (SelfUpdateError, OSError) as exc:
        logger.exception("self-update failed.")
        print(f"user-updater: {exc}", file=sys.stderr)
        return 1

    logger.info("self-update completed (%s -> %s).", previous_commit[:12], new_commit[:12])
    print(f"Updater updated from {previous_commit[:12]} to {new_commit[:12]}.")
    return 0


def _auto_self_update(system_mode: bool, logger, source_setting: str | None) -> None:
    """Self-update from the configured source right before scheduled update work."""
    from . import selfupdate as su

    if not source_setting:
        logger.debug("No self-update source is configured; automatic self-update is off.")
        return
    paths = system_paths() if system_mode else user_paths()
    base_dir = paths.state.parent
    try:
        source = su.resolve_source(
            Path.home(),
            base_dir,
            system_mode=system_mode,
            source_path=source_setting,
            branch=None,
        )
        logger.info(
            "Automatic self-update check started (source=%s branch=%s).",
            source.path,
            source.branch,
        )
        previous_commit = su.current_commit(source.path)
        if su.has_pending_update(base_dir):
            new_commit = previous_commit
            logger.info(
                "Retrying the pending automatic self-update installation at %s.",
                new_commit[:12],
            )
        else:
            new_commit = su.pull_latest(source, on_log=logger.info)
            if new_commit == previous_commit:
                logger.info("Automatic self-update found no new commits.")
                return
            su.record_pending_update(base_dir, new_commit, private=not system_mode)
        logger.info(
            "Automatic self-update updating (%s -> %s).",
            previous_commit[:12],
            new_commit[:12],
        )
        su.reinstall(source, on_log=logger.info)
        su.refresh_integration(source, on_log=logger.info)
        su.clear_pending_update(base_dir)
    except Exception as exc:  # noqa: BLE001 - the tick must proceed regardless
        logger.info("Automatic self-update skipped: %s", exc)
        return

    logger.info(
        "Automatic self-update completed (%s -> %s).",
        previous_commit[:12],
        new_commit[:12],
    )
    arguments = [
        str(source.bin_dir / "user-updater"),
        "tick",
        "--system" if system_mode else "--user",
    ]
    logger.info("Restarting the update run with the updated version.")
    try:
        os.execve(arguments[0], arguments, os.environ)
    except OSError as exc:
        logger.info("Continuing with the running version: %s", exc)


def _tick(system_mode: bool) -> int:
    paths = system_paths() if system_mode else user_paths()
    if system_mode:
        _require_root("machine-wide update service")
    logger = configure_logging(paths.log_file, private=not system_mode)
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    jobs: list[tuple[str, UpdateService, StateStore]] = []
    state_mode = 0o644 if system_mode else 0o600
    failed = False

    if system_mode and policy.updates.run_system:
        system_policy = dataclasses.replace(
            policy,
            updates=dataclasses.replace(
                policy.updates,
                run_user_tools=False,
                allow_custom_user_tools=False,
            ),
        )
        system_store = StateStore(paths.state, file_mode=state_mode)
        builder = BuilderAccountManager(paths.builder_home, paths.sudoers, system_policy)
        system_workflow = UpdateWorkflow(
            system_policy,
            builder_manager=builder,
            session_detector=lambda: [],
            test_outcome=lambda: consume_test_outcome(paths.policy, "system"),
            script_root=paths.policy.parent / "scripts",
        )
        jobs.append(
            (
                "system",
                UpdateService(
                    system_policy,
                    system_store,
                    system_workflow,
                    request_homes=local_request_homes,
                    on_log=logger.info,
                    task_id="system",
                    lock_file=paths.state.parent / "locks" / "system.lock",
                    internet_gate=InternetStabilityGate(
                        stable_seconds=system_policy.network.stable_seconds
                    ),
                ),
                system_store,
            )
        )

    desktop_users: list[DesktopUser] = []
    if policy.updates.run_user_tools or not system_mode:
        desktop_users = detect_graphical_users() if system_mode else [_current_desktop_user()]
    if desktop_users:
        for user in desktop_users:
            user_policy = _user_policy_for(user, policy, logger)
            user_state_path = (
                paths.user_state_dir / f"{user.uid}.json" if system_mode else paths.state
            )
            user_store = StateStore(
                user_state_path,
                file_mode=0o400 if system_mode else state_mode,
                owner_uid=user.uid if system_mode else None,
                owner_gid=user.gid if system_mode else None,
            )
            user_history_store = None
            if system_mode:
                try:
                    user_store.ensure_permissions()
                    user_history_store = RunHistoryStore(
                        history_path_for_state(user_state_path),
                        file_mode=0o400,
                        owner_uid=user.uid,
                        owner_gid=user.gid,
                    )
                    user_history_store.ensure_permissions()
                except (StateError, HistoryError) as exc:
                    failed = True
                    logger.info(
                        "Skipping user-tools:%s because its state storage is inaccessible: %s",
                        user.username,
                        exc,
                    )
                    continue

            def sessions_for_user(selected: DesktopUser = user) -> list[DesktopUser]:
                return [selected]

            def request_homes_for_user(selected: DesktopUser = user) -> list[RequestHome]:
                return [RequestHome(selected.home, selected.uid)]

            user_workflow = UpdateWorkflow(
                user_policy,
                builder_manager=None,
                session_detector=sessions_for_user,
                test_outcome=lambda: consume_test_outcome(paths.policy, "user_tools"),
            )
            user_output_log = (
                _private_user_output_callback(
                    paths.user_state_dir / f"{user.uid}.log",
                    user.uid,
                    user.gid,
                )
                if system_mode
                else None
            )
            jobs.append(
                (
                    f"user-tools:{user.username}",
                    UpdateService(
                        user_policy,
                        user_store,
                        user_workflow,
                        request_homes=request_homes_for_user,
                        on_log=logger.info,
                        task_id="user-tools",
                        response_minutes=policy.schedule.user_tools_response_minutes,
                        lock_file=(paths.state.parent / "locks" / f"user-tools-{user.uid}.lock"),
                        history_store=user_history_store,
                        log_output=not system_mode,
                        on_output_log=user_output_log,
                        internet_gate=InternetStabilityGate(
                            stable_seconds=user_policy.network.stable_seconds
                        ),
                    ),
                    user_store,
                )
            )

    if not jobs:
        logger.debug("No update tasks are enabled or due for a logged-in user.")
        return int(failed)

    previous_states: dict[str, object] = {}
    readable_jobs: list[tuple[str, UpdateService, StateStore]] = []
    for name, service, state_store in jobs:
        try:
            previous_states[name] = state_store.load()
        except (StateError, HistoryError) as exc:
            failed = True
            logger.info("Skipping %s because its state could not be read: %s", name, exc)
            continue
        readable_jobs.append((name, service, state_store))
    jobs = readable_jobs
    if not jobs:
        return int(failed)

    if policy.updates.self_update_source:
        now = datetime.now().astimezone()
        unreadable_scheduled_states: set[str] = set()
        scheduled_imminent = False
        for name, service, _state_store in jobs:
            try:
                imminent = (
                    getattr(service, "coordinator", None) is not None
                    and service.coordinator.scheduled_run_is_imminent(now)
                )
            except (StateError, HistoryError) as exc:
                failed = True
                logger.info("Skipping %s because its state could not be read: %s", name, exc)
                unreadable_scheduled_states.add(name)
                continue
            scheduled_imminent = scheduled_imminent or imminent
        if unreadable_scheduled_states:
            jobs = [job for job in jobs if job[0] not in unreadable_scheduled_states]
        if scheduled_imminent:
            # Right before scheduled update work, bring the installed app
            # itself up to date; this may re-exec the tick with new code.
            _auto_self_update(system_mode, logger, policy.updates.self_update_source)

    if not jobs:
        return int(failed)

    with ThreadPoolExecutor(max_workers=min(16, len(jobs))) as pool:
        futures = {
            pool.submit(service.tick): (name, state_store, previous_states[name])
            for name, service, state_store in jobs
        }
        for future in as_completed(futures):
            name, state_store, previous_state = futures[future]
            try:
                action = future.result()
                state = state_store.load()
            except (StateError, HistoryError) as exc:
                failed = True
                logger.info(
                    "Skipping %s because its state could not be read or written: %s",
                    name,
                    exc,
                )
                continue
            if state != previous_state:
                logger.info(
                    "task=%s scheduler=%s phase=%s message=%s",
                    name,
                    action.value,
                    state.phase,
                    state.message,
                )
            failed = failed or action is TickAction.RECOVERED_INTERRUPTED_RUN
            failed = failed or (
                action is TickAction.RUN
                and state.phase == "failed"
                and state.returncode not in (None, 0)
            )
    return int(failed)


def _retry(system_mode: bool) -> int:
    if not system_mode:
        return _retry_user()

    paths = system_paths()
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    if not policy.updates.run_system:
        raise ValueError("machine-wide updates are disabled by administrator policy")
    state_store = StateStore(paths.state, file_mode=0o644)
    state = state_store.load()
    if state.phase != "failed":
        raise ValueError("only a failed machine-wide update can be retried")
    if state.manual_retries_used >= policy.retry.system.user_manual_attempts:
        raise ValueError(
            "user-requested system retries are disabled or exhausted by administrator policy"
        )

    executable = _executable_path().resolve()
    if os.geteuid() != 0:
        _require_trusted_system_install(executable)
        pkexec = shutil.which("pkexec")
        if pkexec is None:
            raise RuntimeError("pkexec is required to authorize a machine-wide retry")
        result = subprocess.run(
            [pkexec, str(executable), "system-retry"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.stdout:
            print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
        if result.stderr:
            print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n")
        return result.returncode

    _require_trusted_system_install(executable)
    logger = configure_logging(paths.log_file)
    system_policy = dataclasses.replace(
        policy,
        updates=dataclasses.replace(
            policy.updates,
            run_user_tools=False,
            allow_custom_user_tools=False,
        ),
    )
    builder = BuilderAccountManager(paths.builder_home, paths.sudoers, system_policy)
    workflow = UpdateWorkflow(
        system_policy,
        builder_manager=builder,
        session_detector=lambda: [],
        test_outcome=lambda: consume_test_outcome(paths.policy, "system"),
        script_root=paths.policy.parent / "scripts",
    )
    service = UpdateService(
        system_policy,
        state_store,
        workflow,
        request_homes=local_request_homes,
        on_log=logger.info,
        task_id="system",
        lock_file=paths.state.parent / "locks" / "system.lock",
        internet_gate=InternetStabilityGate(
            stable_seconds=system_policy.network.stable_seconds
        ),
    )
    action = service.retry_failed()
    if action is TickAction.WORKER_ALREADY_ACTIVE:
        raise RuntimeError("an update worker is already active")
    final_state = state_store.load()
    print(final_state.message)
    return int(final_state.phase == "failed")


def _run_system_now(system_mode: bool) -> int:
    if not system_mode:
        raise ValueError("immediate machine-wide updates require --system")
    _require_root("immediate machine-wide updates")
    executable = _executable_path()
    _require_trusted_system_install(executable)
    paths = system_paths()
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    if not policy.updates.run_system:
        raise ValueError("machine-wide updates are disabled by administrator policy")

    system_policy = dataclasses.replace(
        policy,
        updates=dataclasses.replace(
            policy.updates,
            run_user_tools=False,
            allow_custom_user_tools=False,
        ),
    )
    logger = configure_logging(paths.log_file)
    state_store = StateStore(paths.state, file_mode=0o644)
    builder = BuilderAccountManager(paths.builder_home, paths.sudoers, system_policy)
    workflow = UpdateWorkflow(
        system_policy,
        builder_manager=builder,
        session_detector=lambda: [],
        test_outcome=lambda: consume_test_outcome(paths.policy, "system"),
        script_root=paths.policy.parent / "scripts",
    )
    service = UpdateService(
        system_policy,
        state_store,
        workflow,
        request_homes=local_request_homes,
        on_log=logger.info,
        task_id="system",
        lock_file=paths.state.parent / "locks" / "system.lock",
        internet_gate=InternetStabilityGate(
            stable_seconds=system_policy.network.stable_seconds
        ),
    )
    action = service.run_now()
    if action is TickAction.WORKER_ALREADY_ACTIVE:
        raise RuntimeError("a machine-wide update is already running")
    if action is TickAction.RECOVERED_INTERRUPTED_RUN:
        print(state_store.load().message)
        return 1
    final_state = state_store.load()
    print(final_state.message)
    return int(final_state.phase == "failed")


def _run_user_tools_now(system_mode: bool) -> int:
    """Start personal-tool updates for every active local desktop user."""
    if not system_mode:
        raise ValueError("immediate user-tool updates require --system")
    _require_root("immediate personal-tool updates")
    executable = _executable_path()
    _require_trusted_system_install(executable)
    paths = system_paths()
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    if not policy.updates.run_user_tools:
        raise ValueError("personal-tool updates are disabled by administrator policy")

    logger = configure_logging(paths.log_file)
    desktop_users = detect_graphical_users()
    if not desktop_users:
        logger.info("No active local desktop session; skipping immediate personal-tool updates.")
        return 0

    def run_user(user: DesktopUser) -> tuple[DesktopUser, TickAction, str]:
        user_policy = _user_policy_for(user, policy, logger)
        state_store = StateStore(paths.user_state_dir / f"{user.uid}.json", file_mode=0o644)
        workflow = UpdateWorkflow(
            user_policy,
            builder_manager=None,
            session_detector=lambda selected=user: [selected],
            test_outcome=lambda: consume_test_outcome(paths.policy, "user_tools"),
        )
        service = UpdateService(
            user_policy,
            state_store,
            workflow,
            request_homes=lambda selected=user: [RequestHome(selected.home, selected.uid)],
            on_log=logger.info,
            task_id="user-tools",
            response_minutes=policy.schedule.user_tools_response_minutes,
            lock_file=paths.state.parent / "locks" / f"user-tools-{user.uid}.lock",
            internet_gate=InternetStabilityGate(
                stable_seconds=user_policy.network.stable_seconds
            ),
        )
        action = service.run_now()
        state = state_store.load()
        logger.info(
            "task=user-tools:%s scheduler=%s phase=%s message=%s",
            user.username,
            action.value,
            state.phase,
            state.message,
        )
        return user, action, state.phase

    failed = False
    with ThreadPoolExecutor(max_workers=min(16, len(desktop_users))) as pool:
        futures = {pool.submit(run_user, user): user for user in desktop_users}
        for future in as_completed(futures):
            user, action, phase = future.result()
            if action is TickAction.WORKER_ALREADY_ACTIVE:
                logger.info("Personal-tool updates are already running for %s.", user.username)
                continue
            failed = failed or action is TickAction.RECOVERED_INTERRUPTED_RUN or phase == "failed"
    return int(failed)


def _current_user_update_service() -> tuple[int, StateStore, UpdateService]:
    """Build the same locked, network-gated user-tools worker used by the timer."""
    if os.geteuid() == 0:
        raise ValueError("personal-tool actions must be requested by the owning user")
    paths = user_paths()
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    logger = configure_logging(paths.log_file, private=True)
    user = _current_desktop_user()
    user_policy = _user_policy_for(user, policy, logger)
    store = StateStore(paths.state, file_mode=0o600)
    workflow = UpdateWorkflow(
        user_policy,
        builder_manager=None,
        session_detector=lambda: [user],
        test_outcome=lambda: consume_test_outcome(paths.policy, "user_tools"),
    )
    service = UpdateService(
        user_policy,
        store,
        workflow,
        request_homes=lambda: [RequestHome(user.home, user.uid)],
        on_log=logger.info,
        task_id="user-tools",
        response_minutes=policy.schedule.user_tools_response_minutes,
        lock_file=paths.state.parent / "locks" / f"user-tools-{user.uid}.lock",
        log_output=True,
        internet_gate=InternetStabilityGate(
            stable_seconds=user_policy.network.stable_seconds
        ),
    )
    return user_policy.network.stable_seconds, store, service


def _run_current_user_now(system_mode: bool) -> int:
    """Run personal-tool updates for the invoking user without a response window."""
    if system_mode:
        raise ValueError("user-scoped run-now must not use --system")
    _stable_seconds, store, service = _current_user_update_service()
    action = service.run_now(message="You started personal-tool updates.")
    if action is TickAction.WORKER_ALREADY_ACTIVE:
        raise RuntimeError("your personal-tool update worker is already active")
    if action is TickAction.RECOVERED_INTERRUPTED_RUN:
        print(store.load().message)
        return 1
    state = store.load()
    print(state.message)
    return int(state.phase == "failed")


def _schedule_current_user_prompt(system_mode: bool) -> int:
    """Create a due personal-tool prompt for the invoking user."""
    if system_mode:
        raise ValueError("user-scoped prompt scheduling must not use --system")
    stable_seconds, store, service = _current_user_update_service()
    action = service.schedule_prompt_now()
    if action is TickAction.WORKER_ALREADY_ACTIVE:
        raise RuntimeError("your personal-tool update worker is already active")
    state = store.load()
    if action is TickAction.WAITING_FOR_INTERNET:
        print(
            "The personal-tool prompt will appear after internet has been stable for "
            f"{stable_seconds} seconds."
        )
    else:
        print(state.message)
    return 0


def _schedule_system_prompt() -> int:
    """Request a machine-wide prompt through the installed polkit helper."""
    if os.geteuid() == 0:
        return _schedule_prompt("system", system_mode=True)

    executable = _executable_path()
    _require_trusted_system_install(executable)
    pkexec = shutil.which("pkexec")
    if pkexec is None:
        raise RuntimeError("pkexec is required to schedule a machine-wide update prompt")
    helper = executable.with_name("user-updater-admin")
    result = subprocess.run(
        [pkexec, str(helper), "schedule-system-prompt"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.stdout:
        print(result.stdout, end="" if result.stdout.endswith("\n") else "\n")
    if result.stderr:
        print(result.stderr, file=sys.stderr, end="" if result.stderr.endswith("\n") else "\n")
    return result.returncode


def _schedule_prompt(task_id: str, system_mode: bool) -> int:
    """Schedule a due response prompt without immediately running update commands."""
    if not system_mode:
        raise ValueError("scheduling administrator update prompts requires --system")
    _require_root("scheduling administrator update prompts")
    executable = _executable_path()
    _require_trusted_system_install(executable)
    paths = system_paths()
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    logger = configure_logging(paths.log_file)

    if task_id == "system":
        if not policy.updates.run_system:
            raise ValueError("machine-wide updates are disabled by administrator policy")
        system_policy = dataclasses.replace(
            policy,
            updates=dataclasses.replace(
                policy.updates,
                run_user_tools=False,
                allow_custom_user_tools=False,
            ),
        )
        state_store = StateStore(paths.state, file_mode=0o644)
        builder = BuilderAccountManager(paths.builder_home, paths.sudoers, system_policy)
        workflow = UpdateWorkflow(
            system_policy,
            builder_manager=builder,
            session_detector=lambda: [],
            test_outcome=lambda: consume_test_outcome(paths.policy, "system"),
            script_root=paths.policy.parent / "scripts",
        )
        service = UpdateService(
            system_policy,
            state_store,
            workflow,
            request_homes=local_request_homes,
            on_log=logger.info,
            task_id="system",
            lock_file=paths.state.parent / "locks" / "system.lock",
            internet_gate=InternetStabilityGate(
                stable_seconds=system_policy.network.stable_seconds
            ),
        )
        action = service.schedule_prompt_now()
        if action is TickAction.WORKER_ALREADY_ACTIVE:
            raise RuntimeError("the system update worker is already active")
        if action is TickAction.WAITING_FOR_INTERNET:
            print(
                "The system update prompt will be shown after internet has been stable for "
                f"{policy.network.stable_seconds} seconds."
            )
        else:
            print(state_store.load().message)
        return 0

    if task_id != "user-tools":
        raise ValueError(f"unknown update task: {task_id}")
    if not policy.updates.run_user_tools:
        raise ValueError("personal-tool updates are disabled by administrator policy")
    desktop_users = detect_graphical_users()
    if not desktop_users:
        raise ValueError("there is no active local desktop session to schedule")

    scheduled_users: list[str] = []
    waiting_for_internet: list[str] = []
    errors: list[str] = []
    for user in desktop_users:
        user_policy = _user_policy_for(user, policy, logger)
        state_store = StateStore(paths.user_state_dir / f"{user.uid}.json", file_mode=0o644)
        workflow = UpdateWorkflow(
            user_policy,
            builder_manager=None,
            session_detector=lambda selected=user: [selected],
            test_outcome=lambda: consume_test_outcome(paths.policy, "user_tools"),
        )
        service = UpdateService(
            user_policy,
            state_store,
            workflow,
            request_homes=lambda selected=user: [RequestHome(selected.home, selected.uid)],
            on_log=logger.info,
            task_id="user-tools",
            response_minutes=policy.schedule.user_tools_response_minutes,
            lock_file=paths.state.parent / "locks" / f"user-tools-{user.uid}.lock",
            internet_gate=InternetStabilityGate(
                stable_seconds=user_policy.network.stable_seconds
            ),
        )
        try:
            action = service.schedule_prompt_now()
        except ValueError as exc:
            errors.append(f"{user.username}: {exc}")
            continue
        if action is TickAction.WORKER_ALREADY_ACTIVE:
            errors.append(f"{user.username}: the personal-tool update worker is already active")
            continue
        scheduled_users.append(user.username)
        if action is TickAction.WAITING_FOR_INTERNET:
            waiting_for_internet.append(user.username)

    if not scheduled_users:
        detail = "; ".join(errors) if errors else "no personal-tool prompts were scheduled"
        raise ValueError(detail)
    if waiting_for_internet:
        print(
            "Queued personal-tool update prompt(s) for "
            f"{', '.join(waiting_for_internet)}. Users will be notified after internet has "
            f"been stable for {policy.network.stable_seconds} seconds; updates begin after "
            "their response windows."
        )
    else:
        print(
            "Scheduled personal-tool update prompt(s) for "
            f"{', '.join(scheduled_users)}. Updates start after their response windows."
        )
    for error in errors:
        print(f"Could not schedule prompt: {error}", file=sys.stderr)
    return int(bool(errors))


def _retry_user() -> int:
    managed_paths = system_paths()
    if managed_paths.policy.is_file():
        if os.getuid() == 0:
            raise ValueError("personal-tool retries must be requested by the owning user")
        policy = load_policy(managed_paths.policy)
        if not policy.updates.run_user_tools:
            raise ValueError("personal tool updates are disabled by administrator policy")
        state_path = managed_paths.user_state_dir / f"{os.getuid()}.json"
        state = StateStore(state_path, file_mode=0o644).load()
        if state.phase != "failed" or state.run_id is None:
            raise ValueError("only a failed personal-tool update can be retried")
        if state.manual_retries_used >= policy.retry.user_tools.user_manual_attempts:
            raise ValueError(
                "user-requested personal-tool retries are disabled or exhausted by policy"
            )
        save_request(
            task_request_path(Path.home(), "user-tools"),
            UserRequest(state.run_id, "retry"),
        )
        print("Personal-tool retry request submitted to the system updater.")
        return 0

    paths = user_paths()
    policy = load_policy(paths.policy if paths.policy.exists() else None)
    state = StateStore(paths.state, file_mode=0o600).load()
    if state.phase != "failed" or state.run_id is None:
        raise ValueError("only a failed personal-tool update can be retried")
    if state.manual_retries_used >= policy.retry.user_tools.user_manual_attempts:
        raise ValueError("personal-tool retries are disabled or exhausted by administrator policy")
    save_request(
        task_request_path(Path.home(), "user-tools"),
        UserRequest(state.run_id, "retry"),
    )
    # The request is owner-written; the normal worker consumes it under its lock.
    return _tick(system_mode=False)


def _user_policy_for(user: DesktopUser, policy, logger):
    preferences_path = user.home / ".config" / "user-updater" / "tool_preferences.json"
    if not preferences_path.exists():
        legacy_preferences_path = user.home / ".config" / "user_updater" / "tool_preferences.json"
        if legacy_preferences_path.exists() or legacy_preferences_path.is_symlink():
            preferences_path = legacy_preferences_path
    preferences = UserToolPreferenceStore(
        preferences_path,
        owner_uid=user.uid,
    )
    try:
        selected = preferences.load_all(
            policy.updates.user_tools,
            admin_allows_custom=policy.updates.allow_custom_user_tools,
        )
    except ToolPreferenceError as exc:
        logger.info(
            "Ignoring invalid personal tool preferences for %s; using admin defaults: %s",
            user.username,
            exc,
        )
        selected_tools = policy.updates.user_tools
        custom_tools_enabled = policy.updates.allow_custom_user_tools
    else:
        selected_tools = selected.tools
        custom_tools_enabled = selected.custom_tools
    return dataclasses.replace(
        policy,
        updates=dataclasses.replace(
            policy.updates,
            run_system=False,
            run_user_tools=True,
            user_tools=selected_tools,
            allow_custom_user_tools=custom_tools_enabled,
        ),
    )


def _history(system_mode: bool, limit: int) -> int:
    if not 1 <= limit <= 20:
        raise ValueError("history limit must be between 1 and 20")
    paths = system_paths() if system_mode else user_paths()
    sources: list[tuple[str, Path, int]] = []
    if system_mode:
        sources.append(("System", paths.state, 0o644))
        for state_path in sorted(paths.user_state_dir.glob("*.json")):
            if not state_path.stem.isdecimal():
                continue
            try:
                username = pwd.getpwuid(int(state_path.stem)).pw_name
            except (ValueError, KeyError):
                username = f"UID {state_path.stem}"
            sources.append((f"{username} user tools", state_path, 0o644))
    elif (managed := system_paths()).policy.is_file():
        sources.append(
            (
                "Personal tools",
                managed.user_state_dir / f"{os.getuid()}.json",
                0o644,
            )
        )
    else:
        sources.append(("Personal tools", paths.state, 0o600))

    entries: list[tuple[str, RunRecord]] = []
    had_error = False
    for label, state_path, file_mode in sources:
        try:
            records = RunHistoryStore(
                history_path_for_state(state_path), file_mode=file_mode
            ).load()
        except HistoryError as exc:
            print(f"{label} history: {exc}", file=sys.stderr)
            had_error = True
            continue
        entries.extend((label, record) for record in records)

    entries.sort(key=lambda item: _history_timestamp(item[1]), reverse=True)
    if not entries:
        print("No completed update runs recorded.")
    for label, record in entries[:limit]:
        print(
            f"{_format_history_time(record.finished_at)}\t{label}/{record.task}\t"
            f"{record.phase}\t{record.message}"
        )
    return int(had_error)


def _logs(system_mode: bool, lines: int, output: Path | None) -> int:
    if not 1 <= lines <= 10_000:
        raise ValueError("log line count must be between 1 and 10000")
    paths = system_paths() if system_mode else user_paths()
    log_file = current_log_path(paths.log_file)
    content = log_file.read_bytes()
    if output is not None:
        destination = Path(output)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        descriptor = os.open(destination, flags, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError:
            destination.unlink(missing_ok=True)
            raise
        print(f"Exported current updater log to {destination}")
        return 0
    text = content.decode("utf-8", errors="replace").splitlines()
    print("\n".join(text[-lines:]))
    return 0


def _history_timestamp(record: RunRecord) -> float:
    if record.finished_at is None:
        return 0.0
    try:
        return datetime.fromisoformat(record.finished_at).timestamp()
    except (OverflowError, OSError, ValueError):
        return 0.0


def _format_history_time(value: str | None) -> str:
    if value is None:
        return "time unknown"
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M %Z")
    except (OverflowError, OSError, ValueError):
        return "time unknown"


def _status(system_mode: bool) -> int:
    paths = system_paths() if system_mode else user_paths()
    try:
        state = StateStore(paths.state).load()
    except StateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Status: {state.phase}\n{state.message}")
    if state.next_scheduled_at:
        print(f"Next scheduled time: {state.next_scheduled_at}")
    if state.last_output and (not system_mode or os.geteuid() == 0):
        print("\n".join(state.last_output[-10:]))
    if system_mode:
        for user_state_path in sorted(paths.user_state_dir.glob("*.json")):
            if not user_state_path.stem.isdecimal():
                continue
            try:
                username = pwd.getpwuid(int(user_state_path.stem)).pw_name
            except (ValueError, KeyError):
                username = f"uid {user_state_path.stem}"
            try:
                user_state = StateStore(user_state_path).load()
            except StateError as exc:
                print(f"\n{username} user-tool updates: {exc}")
                continue
            print(f"\n{username} user-tool updates: {user_state.phase}\n{user_state.message}")
    return 0


def _doctor() -> int:
    checks = {
        "systemd": shutil.which("systemctl"),
        "topgrade": shutil.which("topgrade"),
        "visudo": shutil.which("visudo"),
        "pkexec": shutil.which("pkexec"),
        "Qt desktop": "PySide6" if _pyside_available() else None,
    }
    failed = False
    for name, value in checks.items():
        status = "available" if value else "missing"
        print(f"{name}: {status}{f' ({value})' if value else ''}")
        if name in {"systemd", "Qt desktop"} and not value:
            failed = True
    if not checks["topgrade"]:
        print(
            "Install topgrade with your distribution's package manager before "
            "enabling system updates."
        )
    return int(failed)


def _write_admin_policy() -> int:
    encoded = sys.stdin.read(65_537)
    if len(encoded) > 65_536:
        raise ValueError("administrator policy payload is too large")
    raw = json.loads(encoded)
    _write_admin_policy_mapping(raw)
    return 0


def _write_admin_policy_mapping(raw: object) -> None:
    executable = Path(sys.argv[0])
    if not executable.is_absolute():
        executable = Path.cwd() / executable
    _require_trusted_system_install(executable.absolute())
    if not isinstance(raw, dict):
        raise ValueError("administrator policy must be a JSON object")
    paths = system_paths()
    saved = write_policy(paths.policy, raw)
    logger = configure_logging(Path("/var/log/user-updater/updater.log"))
    logger.info(
        "administrator policy changed: system=%s system_schedule=%s@%s "
        "user_tools=%s user_tools_schedule=%s@%s custom_tools=%s",
        saved.updates.run_system,
        ",".join(saved.schedule.days),
        saved.schedule.time,
        saved.updates.run_user_tools,
        ",".join(saved.schedule.user_tools_days),
        saved.schedule.user_tools_time,
        saved.updates.allow_custom_user_tools,
    )


def _current_desktop_user() -> DesktopUser:
    account = pwd.getpwuid(os.getuid())
    home = Path(account.pw_dir)
    return DesktopUser(
        username=account.pw_name,
        uid=account.pw_uid,
        gid=account.pw_gid,
        home=home,
        runtime_dir=Path(f"/run/user/{account.pw_uid}"),
    )


def _executable_path() -> Path:
    executable = shutil.which("user-updater") or sys.argv[0]
    path = Path(executable)
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.absolute()


def _private_user_output_callback(
    log_file: Path,
    owner_uid: int,
    owner_gid: int,
) -> Callable[[str], None]:
    logger: logging.Logger | None = None

    def write_output(line: str) -> None:
        nonlocal logger
        if logger is None:
            logger = configure_user_output_logging(log_file, owner_uid, owner_gid)
        logger.info("%s", line)

    return write_output


def _require_trusted_system_install(executable: Path) -> None:
    for installed_file in (executable.resolve(), Path(__file__).resolve()):
        for path in (installed_file, *installed_file.parents):
            metadata = path.stat()
            if metadata.st_uid != 0 or metadata.st_mode & 0o022:
                raise RuntimeError(
                    "system mode requires a root-owned, non-writable installation; "
                    "install with `sudo env UV_TOOL_DIR=/opt/user-updater/uv-tools "
                    "UV_TOOL_BIN_DIR=/usr/local/bin uv tool install .` first"
                )


def _require_root(action: str) -> None:
    if os.geteuid() != 0:
        raise RuntimeError(f"{action} requires administrator privileges; rerun with sudo")


def _pyside_available() -> bool:
    try:
        import PySide6  # noqa: F401

        return True
    except ImportError:
        return False


if __name__ == "__main__":
    raise SystemExit(main())
