#!/usr/bin/env python3
import re
import sqlite3
import sys
from pathlib import Path


def parse_version(value):
    if not re.fullmatch(r"\d+\.\d+\.\d+", value):
        raise ValueError(f"invalid version: {value!r}")
    return tuple(int(part) for part in value.split("."))


def version_newer(new, old):
    return parse_version(new) > parse_version(old)


def snapshot_sqlite(source_path, backup_path):
    source = Path(source_path)
    backup = Path(backup_path)
    backup.parent.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        Path(str(backup) + suffix).unlink(missing_ok=True)

    with sqlite3.connect(f"{source.resolve().as_uri()}?mode=ro", uri=True) as src:
        with sqlite3.connect(backup) as dst:
            src.backup(dst)
            integrity = dst.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"backup integrity check failed: {integrity}")


def main(argv):
    if len(argv) == 3 and argv[0] == "version-newer":
        try:
            return 0 if version_newer(argv[1], argv[2]) else 1
        except ValueError as exc:
            print(exc, file=sys.stderr)
            return 2
    if len(argv) == 3 and argv[0] == "snapshot-sqlite":
        try:
            snapshot_sqlite(argv[1], argv[2])
            return 0
        except (OSError, sqlite3.Error, RuntimeError) as exc:
            print(exc, file=sys.stderr)
            return 2
    print(
        "usage: update_support.py version-newer NEW OLD | "
        "snapshot-sqlite SOURCE BACKUP",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
