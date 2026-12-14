# User Updater

User Updater schedules Linux updates and provides a small Qt desktop client.

- **System install:** schedules system updates and each logged-in user's personal tools independently.
- **User-only install:** schedules personal tools for the current account; it never runs system updates.

Before a scheduled run, users get a short response window. They can start personal-tool updates or choose an allowed delay. If nobody responds, the run proceeds automatically. Closing the desktop client does not stop a worker.

## Requirements

- Linux with systemd; a local X11 or Wayland desktop is needed for the GUI.
- Python 3.11+ and [`uv`](https://docs.astral.sh/uv/).
- For system updates: [`topgrade`](https://github.com/topgrade-rs/topgrade), `sudo`, and `visudo`.

Install native tools and Topgrade separately with your distribution's package manager. Check the setup with `user-updater doctor` after installation.

## Installation

Clone the main repository to get started:

```console
git clone https://codeberg.org/marvin1099/user-updater.git
cd user-updater
```

### System-wide

From a trusted checkout, install the application in protected system paths, then create its systemd service and desktop entry:

```console
sudo env \
  UV_TOOL_DIR=/opt/user-updater/uv-tools \
  UV_TOOL_BIN_DIR=/usr/local/bin \
  uv tool install .
sudo user-updater install --system
```

The installer creates a system timer, an administrator policy at `/etc/user-updater/project.yaml`, shared state and logs, and a global desktop entry for existing and future users. Reinstalling preserves the policy and migrates older underscore-named data directories. **Admin settings** asks for polkit authorization; the desktop application itself remains unprivileged.

> System mode runs trusted installed code with elevated privileges. The installation must be root-owned and not writable by group or other users. Do not install it from an untrusted checkout.

### User-only

```console
uv tool install .
user-updater install --user
```

This creates a `systemd --user` timer and a desktop entry. The user service manager must be running, as it normally is during a desktop login. Settings are stored in `~/.config/user-updater/project.yaml`; personal-tool logs are kept in the user's state directory.

## Defaults

| Task | Schedule | Response window |
| --- | --- | --- |
| System updates | Thursday and Sunday at 03:00 local time | 5 minutes; no response means proceed |
| Personal tools | Thursday and Sunday at 18:00 local time | 5 minutes; no response means proceed |

Schedules and response windows can be changed in **Admin settings** or **User settings**.
User-only installs can turn off calendar-based personal-tool prompts without disabling manually
scheduled prompts (including CLI requests), manual updates, or permitted deferrals. A
postponement is persisted; if the computer is off when it is due, the updater resumes it on its
next timer check.

- **Internet:** the connection must be stable for 60 seconds before a prompt or update. The worker checks again before commands start; a pending response is kept while it waits.
- **Rescheduling:** personal-tool delays default to 1, 4, or 24 hours, up to 48 hours total. System delays default to 24 hours and cannot pass the next system schedule. Administrators can disable or adjust either policy.
- **Retries:** up to two automatic retries, 15 minutes apart. User-requested retries are disabled by default and can be limited separately for each task. When system retries are enabled, active users can use their allowed retries without an administrator password.
- **Personal tools:** administrators set the allow-list; users can opt out of allowed tools. Custom user scripts are off by default and always run as their owner.

System updates run through Topgrade under a short-lived builder account. Topgrade cache cleanup is enabled by default and can be changed in Admin settings (`updates.topgrade_cleanup`); on Arch/Garuda, this removes all cached package archives, including rollback copies. The builder's passwordless sudo is restricted to the detected package manager and Flatpak by default; it is not given Docker-group access. Firmware and Docker container updates run as separate, narrowly scoped Topgrade steps under the root-owned worker. The Docker step uses an isolated CLI configuration and targets the local system daemon. Administrators can optionally configure before/after hooks under `/etc/user-updater/scripts/`; root hooks run as root, so enable them only for trusted scripts.

## Configuration and desktop client

The checked-in [`project.yaml`](project.yaml) provides the defaults. System policy is stored at `/etc/user-updater/project.yaml`; user-only policy is stored at `~/.config/user-updater/project.yaml`. Validate a policy with:

```console
user-updater validate-policy /etc/user-updater/project.yaml
```

The compact window shows task status and response controls. **Full details** provides output, retry controls, tool preferences, run history, and log access. Admin settings also includes a testing section; simulated runs never invoke update commands.

Per-user state and personal-tool output are readable only by their owner. The shared system log is readable by local users but writable only by root. Run history keeps up to 20 metadata-only summaries per task. If a worker is interrupted during an update, the next tick marks that run failed rather than replaying a potentially partial update.
Install and uninstall logs include the service, timer, desktop, and polkit file changes, plus systemd reload/enable/start/stop/disable actions. System actions are recorded in the shared log; user actions go to the private user log. `uninstall --purge` removes those logs along with the saved local data.

Automatic window placement and focus/on-top behavior are enabled by default and configurable in settings. Full details includes a quiet-time control using administrator-configured durations (default 1, 4, or 24 hours). Quiet time does not delay updates; pop-ups appear behind other apps when the compositor supports it. KDE Plasma Wayland can use optional `kdotool` for placement; compositors supporting `wlr-layer-shell` can use the optional native bridge.

## Commands

Run these as `user-updater <command>`:

| Purpose | System-wide | User-only |
| --- | --- | --- |
| Show status or history | `status --system`, `history --system` | `status --user`, `history --user` |
| View or export logs | `logs --system` | `logs --user` |
| Open the desktop client | `gui --system` | `gui --user` |
| Request a retry | `retry --system` (polkit) | `retry --user` |
| Start system updates immediately | `run-now --system` (root only) | — |
| Start personal-tool updates immediately | `run-user-tools-now --system` (root only; all active users) | `run-now --user` (this user's tools) |
| Schedule update now | `schedule-prompt --system` (polkit) | `schedule-prompt --user` |
| Update the installed app from its git source | `self-update --system` (root) | `self-update --user` |
| Run one scheduler check | `tick --system` (root; normally systemd) | `tick --user` |
| Install or remove integration | `install --system`, `uninstall --system` | `install --user`, `uninstall --user` |

Add `--output FILE` to export logs. Add `--purge` to uninstall to also remove the policy and saved state. Other useful commands are `user-updater doctor` and `user-updater demo`.

`run-user-tools-now --system` starts personal-tool updates for every active local desktop user. It follows the administrator's tool allow-list and internet-stability settings.

`schedule-prompt --system` requests administrator authorization and creates a machine-wide update
prompt without starting updates immediately. `schedule-prompt --user` does the same for this
account's personal-tool updates. The response window and allowed delays apply; an overdue
postponement resumes on the next timer check after the computer is back on.

`tick --user` runs one check of this account's personal-tool schedule. If an update is due, it may
start that update; it is not a dry run. The system-wide `tick --system` requires root and is
normally run by systemd.

`self-update` updates the installed app from a git clone you control. Because `uv tool install`
copies the code, the installer cannot know where the original clone lives, so record it once with
`--source /path/to/git/clone` (optionally `--branch`); the choice is stored in the corresponding
system or private user state directory. Later runs fetch and fast-forward that clone, reinstall
the tool environment with `uv`, and refresh the units and autostart entry. System scope requires
a root-owned, non-writable clone and administrator privileges. For this machine the recorded
source is `/opt/user-updater/source-81ec9f3`, so `sudo user-updater self-update --system`
performs the whole update. A recorded source that has disappeared is reported and skipped, not
treated as an error; rerun with `--source` to point at a new clone.

The scheduler runs the same self-update automatically **right before a scheduled update cycle
starts**: for system installs that is the system update schedule (and the personal-tool schedule
for the per-user jobs the system worker runs); for user-only installs it is the personal-tool
schedule. Automatic self-updates are configured by the self-update source path setting: **Admin
settings** exposes it for system installs and **User settings** for user-only installs. Leaving
the path empty turns automatic self-updates off; setting it to a git clone path enables them (the
same result as running `self-update --source` once). After applying an update, the running
scheduler check restarts itself with the new version so updates execute on the latest code;
failures are logged and never block the scheduled run.

After a successful system update, the desktop client recommends a reboot and offers a
**Reboot now** button. The recommendation clears on the next boot even if the computer is
restarted outside the updater; personal-tool updates alone do not trigger it.

## Development

```console
uv sync --all-groups
QT_QPA_PLATFORM=offscreen uv run pytest -q
uv run ruff check src tests setup.py
uv build
```

The tests mock system boundaries; the demo uses simulated state and never runs package managers or requests administrator privileges. See [reliability testing](docs/reliability-testing.md) for the VM checklist.

## License

GNU Affero General Public License v3. See [`LICENSE`](LICENSE).
