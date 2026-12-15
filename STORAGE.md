# Virello storage and recovery

Run one bot instance per SQLite database. Before replacing a running container, preserve its current database with SQLite's online backup API. A fresh mount does not migrate an existing database. Never commit the database or upload it to a public channel.

## Deploy and verify

1. Stage a persistent volume at /data. Copy a verified snapshot to /data/timers.db before the first start if migrating live state. Keep the original until migration is verified.
2. Set DATABASE_PATH=/data/timers.db. Without an explicit path the bot uses RAILWAY_VOLUME_MOUNT_PATH/timers.db when that variable is present. Otherwise it uses the working directory, which may be temporary.
3. Run /storagecheck as Leadership. Record the database ID, start count and snapshot path. Confirm a known gang status and the newest /auditlog entry.
4. Redeploy the same version against the same volume. The ID must match, starts must increase, and the saved records must remain. A path match alone cannot prove persistence.

## Backups

The bot checks at startup and hourly. The first successful snapshot per UTC date is integrity checked before publication. The latest 14 snapshots live in backups/ beside the database. Keep an independent private copy for recovery from volume loss. Google Sheets and Discord attachments are outside these SQLite backups.

For recovery, stop the bot, preserve the database and any journal or WAL files together, and copy the chosen snapshot to a new database filename on the volume. Point DATABASE_PATH at that copy and restart. Verify the saved data and /storagecheck before retiring the original.

Run python -m unittest test_bot for isolated tests.
