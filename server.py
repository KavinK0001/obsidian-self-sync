"""Self-hosted Markdown collaboration server. Uses only the Python standard library."""
import argparse
import difflib
import hmac
import json
import os
import re
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_TEXT = 256_000


class Problem(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def valid_path(path):
    if not isinstance(path, str) or len(path) > 1024 or not path.lower().endswith(".md"):
        return False
    return all(part and not part.startswith(".") and not re.search(r'[\\:*?"<>|\x00-\x1f]', part)
               for part in path.split("/"))


def initialize(db):
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS identity(id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS notes(path TEXT PRIMARY KEY, head INTEGER, next_id INTEGER);
        CREATE TABLE IF NOT EXISTS revisions(id INTEGER PRIMARY KEY, path TEXT, text TEXT, ids TEXT);
        CREATE TABLE IF NOT EXISTS receipts(ticket TEXT PRIMARY KEY, digest TEXT, response TEXT);
    """)
    with db:
        db.execute("INSERT INTO identity SELECT ? WHERE NOT EXISTS (SELECT 1 FROM identity)",
                   (uuid.uuid4().hex,))


def snapshot(db, path, rev):
    if rev == 0:
        return "", []
    row = db.execute("SELECT text,ids FROM revisions WHERE path=? AND id=?", (path, rev)).fetchone()
    if not row:
        raise Problem(409, "Unknown revision for this note")
    return row[0], json.loads(row[1])


def save(db, path, text, ids):
    return db.execute("INSERT INTO revisions(path,text,ids) VALUES(?,?,?)",
                      (path, text, json.dumps(ids, separators=(",", ":")))).lastrowid


def merge(base, local, head, first_id):
    """Retain remote insertions. Delete only characters observed by the editor."""
    original, old_ids = base
    current, head_ids = head
    # Trim the common edges so ordinary typing costs linear time even in repetitive notes.
    prefix = 0
    while prefix < min(len(original), len(local)) and original[prefix] == local[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(original), len(local)) - prefix and original[-1-suffix] == local[-1-suffix]:
        suffix += 1
    end_old, end_new = len(original)-suffix, len(local)-suffix
    diff = difflib.SequenceMatcher(None, original[prefix:end_old], local[prefix:end_new])
    local_ids = old_ids[:prefix]
    removed = set()
    insertions = {}
    surviving = set(head_ids)
    # Resolve an insertion anchor even when a peer has deleted its right neighbor.
    right = [None] * (len(old_ids) + 1)
    for i in range(len(old_ids)-1, -1, -1):
        right[i] = old_ids[i] if old_ids[i] in surviving else right[i+1]
    for tag, a, b, c, d in diff.get_opcodes():
        a, b, c, d = a+prefix, b+prefix, c+prefix, d+prefix
        if tag == "equal":
            local_ids.extend(old_ids[a:b])
            continue
        removed.update(old_ids[a:b])
        ids = range(first_id, first_id+d-c)
        first_id += d-c
        local_ids.extend(ids)
        insertions.setdefault(right[a], []).extend(zip(ids, local[c:d]))
    local_ids.extend(old_ids[end_old:])
    merged = []
    for ident, char in zip(head_ids, current):
        merged.extend(insertions.get(ident, ()))
        if ident not in removed:
            merged.append((ident, char))
    merged.extend(insertions.get(None, ()))
    return local_ids, "".join(char for _, char in merged), [i for i, _ in merged], first_id


def sync(db, data):
    import hashlib
    path, base, local, ticket = (data.get(k) for k in ("path", "base", "text", "ticket"))
    if not valid_path(path) or type(base) is not int or not 0 <= base < 2**63:
        raise Problem(400, "Invalid note path or revision")
    if not isinstance(local, str) or len(local) > MAX_TEXT:
        raise Problem(413, "Note exceeds the character limit")
    if not isinstance(ticket, str) or not re.fullmatch("[a-f0-9]{32}", ticket):
        raise Problem(400, "Invalid request ID")
    digest = hashlib.sha256(json.dumps([path, base, local]).encode()).hexdigest()
    with db:
        db.execute("BEGIN IMMEDIATE")
        if data.get("server") != db.execute("SELECT id FROM identity").fetchone()[0]:
            raise Problem(409, "Server database identity changed")
        prior = db.execute("SELECT digest,response FROM receipts WHERE ticket=?", (ticket,)).fetchone()
        if prior:
            if prior[0] != digest:
                raise Problem(409, "Request ID reused")
            return json.loads(prior[1])
        row = db.execute("SELECT head,next_id FROM notes WHERE path=?", (path,)).fetchone()
        head, first = row or (0, 1)
        current = snapshot(db, path, head)
        original = current if base == head else snapshot(db, path, base)
        if base == 0 and head and local and local != current[0]:
            raise Problem(409, "Different existing note at this path. Reconcile the copies first.")
        if base == 0 and head and local == current[0]:
            branch = head
        elif original[0] == local and head:
            branch = base or save(db, path, "", [])
        else:
            ids, merged, merged_ids, first = merge(original, local, current, first)
            if len(merged) > MAX_TEXT:
                raise Problem(413, "Merged note exceeds the character limit")
            branch = save(db, path, local, ids)
            head = branch if ids == merged_ids else save(db, path, merged, merged_ids)
            current = (merged, merged_ids)
            db.execute("INSERT OR REPLACE INTO notes VALUES(?,?,?)", (path, head, first))
        result = dict(head=head, branch=branch, text=current[0])
        db.execute("INSERT INTO receipts VALUES(?,?,?)", (ticket, digest, json.dumps(result)))
        return result


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, data):
        raw = json.dumps(data, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def handle_api(self, method):
        if not hmac.compare_digest(self.headers.get("Authorization", "").encode(),
                                   b"Bearer " + self.server.token):
            return self.reply(401, {"error": "Invalid access token"})
        try:
            with closing(sqlite3.connect(self.server.database, timeout=15)) as db:
                if (method, self.path) == ("GET", "/v1/notes"):
                    result = dict(server=db.execute("SELECT id FROM identity").fetchone()[0],
                                  notes=dict(db.execute("SELECT path,head FROM notes")))
                elif (method, self.path) == ("POST", "/v1/sync"):
                    size = int(self.headers.get("Content-Length", "-1"))
                    if not 0 < size <= MAX_TEXT*12+8192:
                        raise Problem(413, "Invalid request size")
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise Problem(400, "Expected JSON object")
                    result = sync(db, data)
                else:
                    raise Problem(404, "Unknown endpoint")
            self.reply(200, result)
        except Problem as exc:
            self.reply(exc.status, {"error": str(exc)})
        except (ValueError, UnicodeError):
            self.reply(400, {"error": "Invalid request encoding"})
        except sqlite3.Error:
            self.reply(503, {"error": "Database unavailable"})

    def do_GET(self):
        self.handle_api("GET")

    def do_POST(self):
        self.handle_api("POST")

    def log_request(self, *args):
        pass


def vault_token(vault, database):
    config = Path(vault) / ".obsidian/plugins/obsidian-self-sync/data.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    uri = Path(database).resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        identity = db.execute("SELECT id FROM identity").fetchone()
    if not identity or data.get("server") != identity[0]:
        raise ValueError("This vault is paired with a different database")
    token = data.get("token")
    if not isinstance(token, str):
        raise ValueError("Missing saved access token")
    return token


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--db", default="notes.sqlite3")
    parser.add_argument("--token-from-vault", metavar="VAULT", help="Use the token saved in a paired local vault")
    args = parser.parse_args()
    token = os.environ.get("SYNC_TOKEN", "")
    if args.token_from_vault:
        try:
            token = vault_token(args.token_from_vault, args.db)
        except (ValueError, OSError, sqlite3.Error) as exc:
            parser.error(str(exc))
    if len(token) < 24 or not token.isascii():
        parser.error("Set SYNC_TOKEN to at least 24 ASCII characters")
    with closing(sqlite3.connect(args.db)) as connection:
        initialize(connection)
    with ThreadingHTTPServer((args.bind, args.port), Handler) as server:
        server.database, server.token = args.db, token.encode()
        print(f"Listening on {args.bind}:{server.server_port}", flush=True)
        server.serve_forever()
