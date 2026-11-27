import os
import sqlite3
from contextlib import closing
from pathlib import Path


def copy_database(source, target, *, allow_live, restore=False):
    source = Path(source).resolve()
    target = Path(target).resolve()
    if not source.is_file():
        raise ValueError("The source database does not exist")
    if any(Path(f"{target}{suffix}").exists() for suffix in ("", "-wal", "-shm")):
        raise ValueError("The destination or a SQLite sidecar already exists")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    os.close(fd)
    try:
        with (
            closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)) as original,
            closing(sqlite3.connect(target, timeout=5)) as copy,
        ):
            original.execute("BEGIN")
            live = original.execute(
                "SELECT 1 FROM source_posts WHERE source='reddit' LIMIT 1"
            ).fetchone()
            if live and not allow_live:
                raise ValueError(
                    "The snapshot contains Reddit records. Backup authorization is required."
                )
            original.backup(copy, pages=128)
            if copy.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Database integrity check failed")
            copy.execute("PRAGMA secure_delete=ON")
            with copy:
                copy.execute("DELETE FROM web_sessions")
                copy.execute("DELETE FROM login_limits")
                copy.execute("DELETE FROM runtime WHERE key LIKE '%heartbeat'")
                if restore:
                    copy.execute(
                        """UPDATE outbox SET state='cancelled', lease=NULL, error='snapshot_restored'
                           WHERE state IN ('pending','uncertain','sending')"""
                    )
                    copy.execute(
                        "UPDATE outbox SET state='retract', lease=NULL, due=0 WHERE state='deleting'"
                    )
            copy.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            copy.execute("PRAGMA journal_mode=DELETE").fetchone()
    except BaseException:
        target.unlink(missing_ok=True)
        raise
    return target
