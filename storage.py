"""SQLite deployment diagnostics and rotating online backups."""
import os
import sqlite3
import uuid
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path


def database_path():
    configured = os.getenv("DATABASE_PATH")
    mount = os.getenv("RAILWAY_VOLUME_MOUNT_PATH")
    if configured == ":memory:":
        return configured
    if mount and not Path(mount).is_dir():
        raise RuntimeError("Railway volume directory missing. Check the mount before starting.")
    path = Path(configured or Path(mount or ".") / "timers.db").resolve()
    if mount and not path.is_relative_to(Path(mount).resolve()):
        print("WARNING: DATABASE_PATH is outside the Railway volume.")
    if not mount and not configured:
        print("WARNING: local SQLite storage. Verify persistent storage before redeploying.")
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


def initialize(conn):
    with conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS leadership_audit (
            id INTEGER PRIMARY KEY, created INTEGER NOT NULL,
            actor INTEGER NOT NULL, action TEXT NOT NULL, detail TEXT NOT NULL)""")
        conn.execute("INSERT OR IGNORE INTO bot_settings VALUES ('database_id', ?)",
                     (uuid.uuid4().hex,))
        conn.execute("INSERT OR IGNORE INTO bot_settings VALUES ('starts', '0')")
        conn.execute("UPDATE bot_settings SET setting_value=CAST(setting_value AS INTEGER)+1 "
                     "WHERE setting_key='starts'")


def backup(path, day=None):
    if path == ":memory:":
        return
    day = day or datetime.now(timezone.utc).date()
    folder = Path(path).parent / "backups"
    folder.mkdir(mode=0o700, exist_ok=True)
    prefix = Path(path).name + "-"
    target = folder / f"{prefix}{day.isoformat()}.sqlite3"
    if not target.exists():
        tmp = target.with_suffix(".partial")
        tmp.unlink(missing_ok=True)
        try:
            with closing(sqlite3.connect(Path(path).as_uri() + "?mode=ro", uri=True)) as src, \
                    closing(sqlite3.connect(tmp)) as dest:
                src.backup(dest, pages=256)
                if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Backup integrity check failed")
            tmp.replace(target)
        finally:
            tmp.unlink(missing_ok=True)
    snapshots = sorted(folder.glob(prefix + "????-??-??.sqlite3"))
    for old in snapshots[:-14]:
        old.unlink()
    return str(target)
