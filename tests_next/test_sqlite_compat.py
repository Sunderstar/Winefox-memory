"""Regression for SQLite result-code names absent on CPython 3.10."""
import subprocess
import sys
import unittest
from pathlib import Path


class SQLiteCompatibilityTests(unittest.TestCase):
    def test_backup_and_lock_detection_without_sqlite_result_names(self):
        # A fresh process models Python 3.10's missing module constants.
        # Database operations remain real, not mocked.
        code = '''
import sqlite3, tempfile
from pathlib import Path
from contextlib import closing
for name in ('SQLITE_BUSY', 'SQLITE_LOCKED'):
    if hasattr(sqlite3, name):
        delattr(sqlite3, name)
from winefox_next.storage import backup_db, is_busy
with tempfile.TemporaryDirectory() as td:
    source = Path(td) / 'source.db'
    dest = Path(td) / 'copy.db'
    with closing(sqlite3.connect(source)) as conn:
        conn.execute('create table demo (value text)')
        conn.execute('insert into demo values (?)', ('synthetic',))
        conn.commit()
    backup_db(source, dest)
    with closing(sqlite3.connect(dest)) as conn:
        assert conn.execute('select value from demo').fetchone() == ('synthetic',)
    for code in (5, 6, 5 | (1 << 8), 6 | (1 << 8)):
        exc = sqlite3.OperationalError('synthetic error')
        exc.sqlite_errorcode = code
        assert is_busy(exc)
    assert is_busy(sqlite3.OperationalError('database is locked'))
    assert is_busy(sqlite3.OperationalError('database table is locked'))
    assert not is_busy(sqlite3.OperationalError('no such table'))
'''
        result = subprocess.run([sys.executable, '-c', code],
                                cwd=Path(__file__).resolve().parents[1],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
