"""Exercise the real HTTP handler over byte streams in socket-restricted CI."""
import io
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
import sqlite3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from server import Handler, initialize


class Stream:
    def makefile(self, mode, *args):
        return io.BytesIO(Path(sys.argv[2]).read_bytes())

    def sendall(self, data):
        sys.stdout.buffer.write(data)


with closing(sqlite3.connect(sys.argv[1])) as db:
    initialize(db)
Handler(Stream(), ("127.0.0.1", 1), SimpleNamespace(
    database=sys.argv[1], token=b"integration-test-token-123456"))
