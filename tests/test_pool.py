import os
import sqlite3
import unittest
import unittest.mock

import pnitlib.migrations
import pnitlib.pool
from pnitlib.pool import Pool


class FakeConn:
    def __init__(self):
        self.closed = False
        self.broken = False
        self.rollbacks = 0
        self.fail_rollback = False


class FakeDB:
    def __init__(self, n):
        self.n, self.conn, self.postgres, self.url = n, FakeConn(), True, "postgresql://db"

    def rollback(self):
        if self.conn.fail_rollback:
            raise RuntimeError("gone")
        self.conn.rollbacks += 1

    def close(self):
        self.conn.closed = True


class PoolTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.opened = []

        def open_db():
            db = FakeDB(len(self.opened))
            self.opened.append(db)
            return db

        self.pool = Pool(open_db, keep=2, idle=60, clock=lambda: self.now)

    def test_reuses_what_was_given_back_rolled_back(self):
        a = self.pool.take()
        self.pool.give(a)
        self.assertIs(self.pool.take(), a)
        self.assertEqual(a.conn.rollbacks, 1)
        self.assertEqual(len(self.opened), 1)

    def test_each_borrower_gets_its_own(self):
        a, b = self.pool.take(), self.pool.take()
        self.assertIsNot(a, b)
        self.assertEqual(len(self.opened), 2)

    def test_keeps_at_most_keep_idle(self):
        dbs = [self.pool.take() for _ in range(3)]
        for db in dbs:
            self.pool.give(db)
        self.assertEqual([db.conn.closed for db in dbs], [False, False, True])

    def test_one_idle_too_long_is_closed_not_used(self):
        a = self.pool.take()
        self.pool.give(a)
        self.now = 61
        b = self.pool.take()
        self.assertIsNot(b, a)
        self.assertTrue(a.conn.closed)

    def test_broken_ones_are_closed(self):
        a, b = self.pool.take(), self.pool.take()
        a.conn.broken = True
        b.conn.fail_rollback = True
        self.pool.give(a)
        self.pool.give(b)
        self.assertTrue(a.conn.closed and b.conn.closed)
        self.assertNotIn(self.pool.take(), (a, b))

    def test_broken_while_idle_is_closed_not_used(self):
        a = self.pool.take()
        self.pool.give(a)
        a.conn.broken = True
        self.assertIsNot(self.pool.take(), a)
        self.assertTrue(a.conn.closed)


class TakeGiveTest(unittest.TestCase):
    def test_sqlite_is_opened_and_closed_not_pooled(self):
        with unittest.mock.patch.dict(os.environ, {"PNIT_APP_DATABASE_URL": "", "PNIT_FETCH_DATABASE_URL": ""}), \
             unittest.mock.patch.object(pnitlib.migrations, "DB_PATH", ":memory:"):
            db = pnitlib.pool.take()
            self.assertFalse(db.postgres)
            pnitlib.pool.give(db)
        with self.assertRaises(sqlite3.ProgrammingError):
            db.execute("SELECT 1")  # closed


if __name__ == "__main__":
    unittest.main()
