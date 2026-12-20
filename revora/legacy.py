"""Migrate Harvey- and Sellbird-era installs to Revora without losing data."""

from __future__ import annotations

import os
from pathlib import Path

from revora.paths import PROJECT_ROOT

# SQLite's sidecar files move with the database, or recent writes are lost.
# Sellbird files go first so they take priority if both legacy installs exist.
FILES = [
    ("sellbird.yaml", "revora.yaml"),
    ("sellbird.local.yaml", "revora.local.yaml"),
    ("data/sellbird.db", "data/revora.db"),
    ("data/sellbird.db-wal", "data/revora.db-wal"),
    ("data/sellbird.db-shm", "data/revora.db-shm"),
    ("data/sellbird.log", "data/revora.log"),
    ("harvey.yaml", "revora.yaml"),
    ("harvey.local.yaml", "revora.local.yaml"),
    ("data/harvey.db", "data/revora.db"),
    ("data/harvey.db-wal", "data/revora.db-wal"),
    ("data/harvey.db-shm", "data/revora.db-shm"),
    ("data/harvey.log", "data/revora.log"),
]
OLD_PIDS = ("data/sellbird.pid", "data/harvey.pid")
WELCOME = "data/renamed-to-revora"
OLD_WELCOMES = ("data/renamed-from-harvey",)
LEGACY_ENV_PREFIXES = ("SELLBIRD_", "HARVEY_")
ENV_PREFIX_NEW = "REVORA_"


def adopt_legacy_env(environ=os.environ) -> list[str]:
    """Copy older environment settings to REVORA_*; new settings always win."""
    adopted = []
    for prefix in LEGACY_ENV_PREFIXES:
        for name, value in list(environ.items()):
            if not name.startswith(prefix):
                continue
            new = ENV_PREFIX_NEW + name[len(prefix):]
            if new not in environ:
                environ[new] = value
                adopted.append(new)
    return sorted(adopted)


def _old_process_running(root: Path) -> tuple[str, int] | None:
    from revora.pidfile import pid_alive, read_pid

    for relative in OLD_PIDS:
        pid = read_pid(root / relative)
        if pid and pid_alive(pid):
            return relative, pid
    return None


def migrate_files(root: Path = PROJECT_ROOT) -> list[str]:
    """Move legacy files when safe; never overwrite a Revora file."""
    pending = [(root / old, root / new) for old, new in FILES if (root / old).exists()]
    if not pending:
        return []
    running = _old_process_running(root)
    if running:
        relative, pid = running
        return [f"An older process is still running here (process {pid}, "
                f"{relative}). Stop it, then run Revora again to move its files."]

    notes = []
    for old, new in pending:
        old_name, new_name = old.relative_to(root).as_posix(), new.relative_to(root).as_posix()
        if new.exists():
            notes.append(f"Left {old_name} alone: {new_name} already exists. "
                         f"Compare them and keep the one you want.")
            continue
        try:
            old.rename(new)
        except OSError as e:
            notes.append(f"Couldn't move {old_name} to {new_name}: {e.strerror or e}")
            continue
        notes.append(f"Moved {old_name} to {new_name}.")
    if any(n.startswith("Moved ") for n in notes):
        _leave_welcome(root)
    for relative in OLD_PIDS:
        stale = root / relative
        if stale.exists():
            try:
                stale.unlink()
            except OSError:
                pass
    return notes


def _leave_welcome(root: Path) -> None:
    try:
        (root / WELCOME).parent.mkdir(parents=True, exist_ok=True)
        (root / WELCOME).write_text(
            "Legacy files moved to Revora's names. The dashboard says so once, "
            "then deletes this.\n",
            encoding="utf-8",
        )
    except OSError:
        pass


def welcome_pending(root: Path | None = None) -> bool:
    """True until the one-time migration notice is dismissed."""
    root = root or PROJECT_ROOT
    return any((root / relative).exists() for relative in (WELCOME, *OLD_WELCOMES))


def dismiss_welcome(root: Path | None = None) -> None:
    root = root or PROJECT_ROOT
    for relative in (WELCOME, *OLD_WELCOMES):
        try:
            (root / relative).unlink(missing_ok=True)
        except OSError:
            pass
