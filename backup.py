"""Write a consistent copy of the database to stdout, for `just backup`.

SQLite's own backup, so the copy is whole even while the app writes.
"""
import os
import sqlite3
import sys
import tempfile

with tempfile.TemporaryDirectory() as folder:
    copy = os.path.join(folder, "jobs.db")
    source = sqlite3.connect(os.environ["DB_PATH"])
    target = sqlite3.connect(copy)
    source.backup(target)
    target.close()
    source.close()
    with open(copy, "rb") as f:
        sys.stdout.buffer.write(f.read())
