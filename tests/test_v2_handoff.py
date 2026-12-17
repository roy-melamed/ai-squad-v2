from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from ai_squad.v2.handoff import inspect_queue


class InventoryTest(unittest.TestCase):
    def test_read_only_pending_and_unsettled(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.sqlite"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("""
                    CREATE TABLE metadata (key, value);
                    CREATE TABLE findings (subject,reason);
                    CREATE TABLE operations (id,state,body,receipt,result);
                    CREATE TABLE changes (event,item,pending);
                    INSERT INTO metadata VALUES ('project','{"project":"example"}');
                    INSERT INTO operations VALUES ('job','held','private',NULL,NULL);
                    INSERT INTO changes VALUES ('change','card',1);
                """)
            original = path.read_bytes()
            result = inspect_queue(path)
            self.assertEqual(result["unresolved_operations"], 1)
            self.assertEqual(result["pending_items"], ["card"])
            self.assertFalse(result["cutover_ready"])
            self.assertNotIn("private", str(result))
            self.assertEqual(path.read_bytes(), original)
