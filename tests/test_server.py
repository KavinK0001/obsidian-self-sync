import sqlite3
import tempfile
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from server import Problem, initialize, sync


class Collaboration(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "notes.db"
        with closing(sqlite3.connect(self.path)) as db:
            initialize(db)
            self.server = db.execute("SELECT id FROM identity").fetchone()[0]

    def edit(self, base, text, **kwargs):
        data = dict(path="Ideas/☀.md", server=self.server, ticket=uuid.uuid4().hex)
        with closing(sqlite3.connect(self.path)) as db:
            return sync(db, dict(data, base=base, text=text, **kwargs))

    def test_offline_and_inflight_edits(self):
        base = self.edit(0, "abc")["head"]
        self.edit(base, "a🐈bc")
        peer = self.edit(base, "ab好c")
        self.assertEqual(peer["text"], "a🐈b好c")
        self.assertEqual(self.edit(peer["branch"], "ab好c!")["text"], "a🐈b好c!")

    def test_concurrent_replace_and_retry(self):
        base = self.edit(0, "abcdef")["head"]
        key = uuid.uuid4().hex
        first = self.edit(base, "aXf", ticket=key)
        self.assertEqual(self.edit(base, "abcYdef")["text"], "aXYf")
        self.assertEqual(self.edit(base, "aXf", ticket=key), first)
        with self.assertRaises(Problem):
            self.edit(base, "other", ticket=key)

    def test_join_and_bootstrap_collision(self):
        self.edit(0, "first")
        with self.assertRaises(Problem):
            self.edit(0, "second")
        join = self.edit(0, "")
        self.assertEqual(join["text"], "first")
        self.assertIn("word", self.edit(join["branch"], "word")["text"])

    def test_many_writers(self):
        base = self.edit(0, "[]")["head"]
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(lambda i: self.edit(base, f"[<{i}>]"), range(16)))
        final = self.edit(base, "[]")["text"]
        for i in range(16):
            self.assertEqual(final.count(f"<{i}>"), 1)

    def test_invalid_path_revision_and_identity(self):
        head = self.edit(0, "ok")["head"]
        for changes in [dict(path="../unsafe.md"), dict(path=".obsidian/config.md"),
                        dict(server="other"), dict(path="other.md")]:
            with self.assertRaises(Problem):
                self.edit(head, "oops", **changes)

    def test_upgrade_old_database_and_move_before_old_device_rejoins(self):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("INSERT INTO revisions VALUES(1,'old.md','hi','[1,2]')")
            db.execute("INSERT INTO notes VALUES('old.md',1,3)")
            db.commit()
            initialize(db)
            from server import catalog
            first = catalog(db, 0)
            entry, = first["files"]
            self.assertEqual(first["migrated"]["old.md"], entry["id"])
            move = dict(path="old.md", id=entry["id"], op="move", to="new.md",
                        base=1, server=self.server, ticket=uuid.uuid4().hex)
            self.assertEqual(sync(db, move), sync(db, move))
            initialize(db)
            self.assertEqual(catalog(db, 0)["migrated"], first["migrated"])
            changed, = catalog(db, entry["seq"])["files"]
            self.assertEqual(changed["path"], "new.md")
            result = sync(db, dict(move, path="new.md", op="sync", patch=[2,2,"!"],
                                   ticket=uuid.uuid4().hex))
            self.assertEqual(result["text"], "hi!")

    def test_deletion_is_guarded_and_path_reuse_creates_new_identity(self):
        original = self.edit(0, "old")
        stale = original["head"]
        current = self.edit(stale, "edited")
        options = dict(op="delete", id=original["id"])
        with self.assertRaises(Problem):
            self.edit(stale, "", **options)
        key = uuid.uuid4().hex
        deletion = self.edit(current["head"], "", ticket=key, **options)
        new = self.edit(0, "new")
        self.assertNotEqual(new["id"], original["id"])
        self.assertEqual(self.edit(current["head"], "", ticket=key, **options), deletion)
        with self.assertRaises(Problem):
            self.edit(stale, "late", id=original["id"])

    def test_reject_attachment_in_hidden_folder_and_path_collisions(self):
        for path in [".obsidian/plugins/x/main.js", "../image.png", "notes/.trash/x.bin"]:
            with self.assertRaises(Problem):
                self.edit(0, "", path=path)
        self.edit(0, "", path="files/picture.png")
        with self.assertRaises(Problem):
            self.edit(0, "", path="files")

    def test_change_notification_wakes_waiter_after_commit(self):
        from threading import Condition, Event
        from server import wait_for_change
        changes, ready = Condition(), Event()

        def watch():
            with closing(sqlite3.connect(self.path)) as db, changes:
                ready.set()
                return wait_for_change(db, changes, 0, self.server, timeout=2)

        with ThreadPoolExecutor(max_workers=1) as pool:
            waiter = pool.submit(watch)
            self.assertTrue(ready.wait(1))
            self.edit(0, "notify")
            with changes:
                changes.notify_all()
            self.assertTrue(waiter.result(3))
