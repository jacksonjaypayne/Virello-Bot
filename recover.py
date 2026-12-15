"""Recover an encrypted Discord backup to a NEW database, without touching production."""
import argparse
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from nacl.public import PrivateKey, SealedBox


def recover(snapshot, key, destination):
    plaintext = SealedBox(PrivateKey(key.read_bytes())).decrypt(snapshot.read_bytes())
    with tempfile.TemporaryDirectory() as folder:
        temp = Path(folder) / "checked.db"
        temp.write_bytes(plaintext)
        with closing(sqlite3.connect(temp.as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Invalid snapshot")
            conn.execute("SELECT setting_value FROM bot_settings WHERE setting_key='database_id'").fetchone()
            conn.execute("SELECT count(*) FROM gang_statuses").fetchone()
        with destination.open("xb") as out:
            out.write(plaintext)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("snapshot", "key", "destination"):
        parser.add_argument(arg, type=Path)
    recover(**vars(parser.parse_args()))
    print("Recovered database passed SQLite integrity checks.")
