import sqlite3
import subprocess
import sys
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SUPPORT = ROOT / "scripts" / "update_support.py"
RUNTIME = ROOT / "scripts" / "runtime_limits.sh"


def test_version_comparison_rejects_downgrade():
    newer = subprocess.run(
        [sys.executable, str(SUPPORT), "version-newer", "2.4.0", "2.3.9"],
        capture_output=True,
        text=True,
    )
    older = subprocess.run(
        [sys.executable, str(SUPPORT), "version-newer", "2.3.9", "2.4.0"],
        capture_output=True,
        text=True,
    )
    equal = subprocess.run(
        [sys.executable, str(SUPPORT), "version-newer", "2.4.0", "2.4.0"],
        capture_output=True,
        text=True,
    )

    assert newer.returncode == 0
    assert older.returncode == 1
    assert equal.returncode == 1


def test_sqlite_snapshot_includes_rows_still_in_wal(tmp_path):
    source = tmp_path / "source.db"
    backup = tmp_path / "backup.db"
    conn = sqlite3.connect(source)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA wal_autocheckpoint=0")
    conn.execute("CREATE TABLE users (name TEXT)")
    conn.execute("INSERT INTO users VALUES ('kept-in-wal')")
    conn.commit()

    wal = tmp_path / "source.db-wal"
    assert wal.exists() and wal.stat().st_size > 0

    result = subprocess.run(
        [sys.executable, str(SUPPORT), "snapshot-sqlite", str(source), str(backup)],
        capture_output=True,
        text=True,
    )
    conn.close()

    assert result.returncode == 0, result.stderr
    with sqlite3.connect(backup) as restored:
        assert restored.execute("SELECT name FROM users").fetchone()[0] == "kept-in-wal"


def test_runtime_limit_files_contain_12000_connection_baseline(tmp_path):
    systemd_dir = tmp_path / "systemd"
    sysctl_dir = tmp_path / "sysctl"
    compose_path = tmp_path / "compose.override.yml"
    command = (
        f'. "{RUNTIME}"; '
        f'write_systemd_limits "{systemd_dir}" "2rtk"; '
        f'write_sysctl_limits "{sysctl_dir}"; '
        f'write_compose_runtime_override "{compose_path}" "2rtk"; '
        "docker_runtime_args_quoted"
    )
    result = subprocess.run(["bash", "-c", command], capture_output=True, text=True)

    assert result.returncode == 0, result.stderr
    dropin = (systemd_dir / "2rtk.service.d" / "99-high-concurrency.conf").read_text()
    sysctl = (sysctl_dir / "999-2rtk.conf").read_text()
    compose = compose_path.read_text()
    docker_args = result.stdout

    for text in (dropin, sysctl, compose, docker_args):
        assert "65535" in text
    assert "LimitNOFILE=65536" in dropin
    assert "TasksMax=16384" in dropin
    assert "nofile=65536:65536" in docker_args
    assert "pids_limit: 16384" in compose
    assert "stop_grace_period: 25s" in compose
