"""Record the installation source and self-update the installed updater from it."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

RECEIPT_NAME = "install-source.json"
PENDING_UPDATE_NAME = "self-update-pending"

_GIT_TIMEOUT = 120
_READ_TIMEOUT = 30
_REINSTALL_TIMEOUT = 600


class SelfUpdateError(ValueError):
    """Raised when the installation source is unusable or not recorded."""


class SourceMissingError(SelfUpdateError):
    """Raised when the recorded installation source no longer exists."""


@dataclass(frozen=True)
class InstallSource:
    """A local git clone to pull updates from, plus the uv tool locations."""

    scope: str
    path: Path
    branch: str
    tool_dir: Path
    bin_dir: Path


def receipt_path(base_dir: Path) -> Path:
    return Path(base_dir) / RECEIPT_NAME


def pending_update_path(base_dir: Path) -> Path:
    return Path(base_dir) / PENDING_UPDATE_NAME


def has_pending_update(base_dir: Path) -> bool:
    return pending_update_path(base_dir).exists()


def record_pending_update(base_dir: Path, commit: str, *, private: bool) -> None:
    """Atomically mark a pulled commit as needing installation and integration refresh."""
    if not commit.strip():
        raise SelfUpdateError("cannot record an empty pending self-update commit")
    target = pending_update_path(base_dir)
    target.parent.mkdir(mode=0o700 if private else 0o755, parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            os.fchmod(stream.fileno(), 0o600 if private else 0o644)
            stream.write(f"{commit.strip()}\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, target)
        directory_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise SelfUpdateError(f"cannot record a pending self-update: {exc}") from exc


def clear_pending_update(base_dir: Path) -> None:
    pending_update_path(base_dir).unlink(missing_ok=True)


def default_tool_dirs(home: Path, *, system_mode: bool) -> tuple[Path, Path]:
    if system_mode:
        return Path("/opt/user-updater/uv-tools"), Path("/usr/local/bin")
    return (
        Path(home) / ".local/share/uv/tools",
        Path(home) / ".local/bin",
    )


def load_receipt(path: Path) -> InstallSource | None:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError) as exc:
        raise SelfUpdateError(f"cannot read installation source receipt {path}: {exc}") from exc
    try:
        return InstallSource(
            scope=raw["scope"],
            path=Path(raw["path"]),
            branch=raw["branch"],
            tool_dir=Path(raw["tool_dir"]),
            bin_dir=Path(raw["bin_dir"]),
        )
    except (KeyError, TypeError) as exc:
        raise SelfUpdateError(f"malformed installation source receipt {path}: {exc}") from exc


def save_receipt(path: Path, source: InstallSource, *, private: bool) -> None:
    target = Path(path)
    target.parent.mkdir(mode=0o700 if private else 0o755, parents=True, exist_ok=True)
    payload = json.dumps(asdict(source), default=str)
    target.write_text(payload, encoding="utf-8")
    target.chmod(0o600 if private else 0o644)


def require_trusted_clone(path: Path, *, system_mode: bool) -> Path:
    """Reject clones that could hand root (or another user) attacker-controlled code."""
    clone = Path(path).expanduser().resolve()
    if not clone.exists():
        raise SourceMissingError(f"the installation source {clone} does not exist")
    if system_mode:
        _require_trusted_system_tree(clone)
    else:
        try:
            metadata = clone.stat()
        except OSError as exc:
            raise SelfUpdateError(f"cannot access the requested source {clone}: {exc}") from exc
        if metadata.st_uid != os.getuid():
            raise SelfUpdateError(
                f"user self-update requires a clone owned by the current user; {clone} is not"
            )
    git_dir = clone / ".git"
    if git_dir.exists():
        if system_mode and not git_dir.is_dir():
            raise SelfUpdateError(f"system self-update requires a real .git directory in {clone}")
    elif not (clone / "HEAD").exists():
        raise SelfUpdateError(f"{clone} is not a git clone")
    return clone


def _require_trusted_system_tree(clone: Path) -> None:
    """Require every checkout entry to be root-owned and non-writable by others."""
    def fail_walk(error: OSError) -> None:
        raise SelfUpdateError(f"cannot inspect the system self-update source {clone}: {error}")

    for path in (*reversed(clone.parents), clone):
        try:
            metadata = path.lstat()
        except OSError as exc:
            raise SelfUpdateError(f"cannot inspect system self-update path {path}: {exc}") from exc
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            raise SelfUpdateError(f"system self-update parent directory is not trusted: {path}")
        sticky_root_directory = (
            metadata.st_uid == 0 and bool(metadata.st_mode & stat.S_ISVTX)
        )
        if metadata.st_uid != 0 or (
            metadata.st_mode & 0o022 and not sticky_root_directory
        ):
            raise SelfUpdateError(
                "system self-update parent directory must be root-owned and not replaceable "
                f"by group or others: {path}"
            )

    for directory, subdirectories, filenames in os.walk(
        clone, followlinks=False, onerror=fail_walk
    ):
        entries = (
            Path(directory),
            *(Path(directory) / name for name in subdirectories + filenames),
        )
        for path in entries:
            try:
                metadata = path.lstat()
            except OSError as exc:
                raise SelfUpdateError(
                    f"cannot inspect the system self-update source {path}: {exc}"
                ) from exc
            if stat.S_ISLNK(metadata.st_mode):
                raise SelfUpdateError(
                    f"system self-update source contains a symbolic link: {path}"
                )
            if not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
                raise SelfUpdateError(
                    f"system self-update source contains an unsupported file: {path}"
                )
            if metadata.st_uid != 0 or metadata.st_mode & 0o022:
                raise SelfUpdateError(
                    "system self-update requires every checkout file and directory to be "
                    f"root-owned and non-writable by group or others; {path} does not qualify"
                )


def detect_branch(clone: Path) -> str:
    result = _run(
        ["git", "-C", str(clone), "rev-parse", "--abbrev-ref", "HEAD"],
        timeout=_READ_TIMEOUT,
        context=f"cannot determine the current branch of {clone}",
    )
    return result.stdout.strip()


def resolve_source(
    home: Path,
    base_dir: Path,
    *,
    system_mode: bool,
    source_path: str | Path | None,
    branch: str | None,
) -> InstallSource:
    """Return the source to update from, recording a newly supplied one."""
    scope = "system" if system_mode else "user"
    if source_path is not None:
        clone = require_trusted_clone(Path(source_path), system_mode=system_mode)
        tool_dir, bin_dir = default_tool_dirs(home, system_mode=system_mode)
        source = InstallSource(
            scope=scope,
            path=clone,
            branch=branch or detect_branch(clone),
            tool_dir=tool_dir,
            bin_dir=bin_dir,
        )
        save_receipt(receipt_path(base_dir), source, private=not system_mode)
        return source
    source = load_receipt(receipt_path(base_dir))
    if source is None:
        raise SelfUpdateError(
            "no recorded installation source; run once with "
            "--source /path/to/git/clone to record it"
        )
    try:
        trusted_path = require_trusted_clone(source.path, system_mode=system_mode)
    except SourceMissingError as exc:
        raise SourceMissingError(
            f"the recorded installation source {source.path} no longer exists; "
            "rerun with --source to update it"
        ) from exc
    if branch is not None or trusted_path != source.path:
        source = InstallSource(
            scope=source.scope,
            path=trusted_path,
            branch=branch or source.branch,
            tool_dir=source.tool_dir,
            bin_dir=source.bin_dir,
        )
        if branch is not None:
            save_receipt(receipt_path(base_dir), source, private=not system_mode)
    return source


def current_commit(clone: Path) -> str:
    result = _run(
        ["git", "-C", str(clone), "rev-parse", "HEAD"],
        timeout=_READ_TIMEOUT,
        context=f"cannot read the current commit of {clone}",
    )
    return result.stdout.strip()


def pull_latest(source: InstallSource, on_log) -> str:
    """Fetch and fast-forward the clone; return the new commit."""
    clone = source.path
    result = _run(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(clone), "fetch", "origin"],
        timeout=_GIT_TIMEOUT,
        context=f"git fetch failed in {clone}",
        on_log=on_log,
    )
    if result.returncode != 0:
        raise SelfUpdateError(f"git fetch failed in {clone}: {result.stderr.strip()}")
    result = _run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(clone),
            "pull",
            "--ff-only",
            "origin",
            source.branch,
        ],
        timeout=_GIT_TIMEOUT,
        context=f"git pull --ff-only failed in {clone}",
        on_log=on_log,
    )
    if result.returncode != 0:
        raise SelfUpdateError(f"git pull --ff-only failed in {clone}: {result.stderr.strip()}")
    return current_commit(clone)


def reinstall(source: InstallSource, on_log) -> None:
    """Reinstall the tool environment from the updated clone with uv."""
    uv = shutil.which("uv")
    if uv is None:
        raise SelfUpdateError("uv is required to reinstall the updater but was not found")
    environment = dict(os.environ)
    environment["UV_TOOL_DIR"] = str(source.tool_dir)
    environment["UV_TOOL_BIN_DIR"] = str(source.bin_dir)
    result = _run(
        [uv, "tool", "install", "--reinstall", str(source.path)],
        timeout=_REINSTALL_TIMEOUT,
        context="uv tool install failed",
        on_log=on_log,
        env=environment,
    )
    if result.returncode != 0:
        raise SelfUpdateError(f"uv tool install failed: {result.stderr.strip()}")


def refresh_integration(source: InstallSource, on_log) -> None:
    """Run the freshly installed binary's installer to refresh units and entries."""
    arguments = [str(source.bin_dir / "user-updater"), "install", f"--{source.scope}"]
    result = _run(
        arguments,
        timeout=_REINSTALL_TIMEOUT,
        context=f"refreshing the {source.scope} integration failed",
        on_log=on_log,
    )
    if result.returncode != 0:
        raise SelfUpdateError(
            f"refreshing the {source.scope} integration failed: {result.stderr.strip()}"
        )


def _run(
    command: list[str],
    *,
    timeout: int,
    context: str,
    on_log=None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        raise SelfUpdateError(f"{context}: timed out after {timeout} seconds") from exc
    if on_log is not None:
        for line in (result.stdout + result.stderr).splitlines():
            if line.strip():
                on_log(line)
    return result
