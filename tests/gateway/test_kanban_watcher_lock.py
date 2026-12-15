"""A schema change must not cancel the submitter watcher's POSIX lock."""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

from gateway import session_kanban as worker
from hermes_cli.kanban_db_connect import connect_closing
from hermes_cli.sqlite_safe_read import has_live_connection


# POSIX locks are process-wide, so probe SQLite's shared range from another PID.
PROBE = '''
import fcntl, sys
with open(sys.argv[1], 'r+b') as file:
    try:
        fcntl.lockf(file, fcntl.LOCK_EX | fcntl.LOCK_NB, 510, 0x40000002)
    except BlockingIOError:
        print('held')
    else:
        print('free')
'''


@unittest.skipUnless(os.name == 'posix', 'requires POSIX record locks')
class WatcherLockTest(unittest.TestCase):
    def test_reinitialize_while_watching(self):
        done, ready = threading.Event(), threading.Event()
        watchers = []

        @contextmanager
        def observe(conn):
            with closing(conn):
                watchers.append(threading.current_thread())
                conn.execute('SELECT * FROM task_runs LIMIT 1').fetchall()
                with self.assertRaisesRegex(sqlite3.OperationalError, 'readonly'):
                    conn.execute('CREATE TABLE forbidden(x)')
                ready.set()
                yield conn

        with tempfile.TemporaryDirectory() as tmp, patch.object(worker, '_TURNS_DONE', done), \
                patch.object(worker, 'closing', observe):
            db = Path(tmp) / 'kanban #1.synthetic'

            def child(code):
                return subprocess.check_output([sys.executable, '-IB', '-c', code, str(db)],
                                               text=True, timeout=10).strip()

            with connect_closing(db) as conn:
                self.assertEqual(conn.execute('PRAGMA journal_mode').fetchone()[0], 'wal')
            self.assertEqual(child(PROBE), 'free')
            try:
                worker._watch_submitter(db, -1)
                self.assertTrue(ready.wait(5), 'watcher did not open read-only')
                with connect_closing(db):
                    pass
                self.assertEqual(child(PROBE), 'held', 'cached reconnect')
                child("import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                      "c.execute('CREATE TABLE external_change(x)'); c.close()")
                self.assertEqual(child(PROBE), 'held', 'external DDL')
                with connect_closing(db):
                    pass
                self.assertEqual(child(PROBE), 'held', 'schema reinitialization lost lock')
            finally:
                done.set()
                for thread in watchers:
                    thread.join(5)
                    self.assertFalse(thread.is_alive())
                self.assertFalse(has_live_connection(db))
                self.assertEqual(child(PROBE), 'free')
