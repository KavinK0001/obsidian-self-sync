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
