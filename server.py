"""Self-hosted Markdown collaboration server. Uses only the Python standard library."""
import argparse
import base64
import binascii
import hashlib
import difflib
import hmac
import json
import os
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MAX_TEXT = 256_000
MAX_BINARY = 16 * 1024 * 1024


class Problem(ValueError):
    def __init__(self, status, message):
        self.status = status
        super().__init__(message)


def valid_path(path):
    if not isinstance(path, str) or len(path) > 1024:
        return False
    return all(part and not part.startswith(".") and not re.search(r'[\\:*?"<>|\x00-\x1f]', part)
               for part in path.split("/"))


def initialize(db):
    db.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS files(id TEXT PRIMARY KEY, path TEXT, seq INTEGER UNIQUE, deleted INTEGER DEFAULT 0);
        CREATE UNIQUE INDEX IF NOT EXISTS live_paths ON files(path) WHERE deleted=0;
        CREATE TABLE IF NOT EXISTS migrated_paths(path TEXT PRIMARY KEY, id TEXT);
        CREATE TABLE IF NOT EXISTS contents(hash TEXT PRIMARY KEY, bytes BLOB);
        CREATE TABLE IF NOT EXISTS blobs(id TEXT PRIMARY KEY, head INTEGER, content BLOB);

        CREATE TABLE IF NOT EXISTS identity(id TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS notes(path TEXT PRIMARY KEY, head INTEGER, next_id INTEGER);
        CREATE TABLE IF NOT EXISTS revisions(id INTEGER PRIMARY KEY, path TEXT, text TEXT, ids TEXT);
        CREATE TABLE IF NOT EXISTS receipts(ticket TEXT PRIMARY KEY, digest TEXT, response TEXT);
    """)
    with db:
        db.execute("INSERT INTO identity SELECT ? WHERE NOT EXISTS (SELECT 1 FROM identity)",
                   (uuid.uuid4().hex,))
        for (path,) in db.execute("SELECT path FROM notes WHERE path NOT IN (SELECT path FROM files WHERE deleted=0)").fetchall():
            db.execute("INSERT OR IGNORE INTO migrated_paths VALUES(?,?)", (path, register(db, path)))


def check_destination(db, path, moving=None):
    parts = path.split("/")
    for i in range(1, len(parts)):
        parent = "/".join(parts[:i])
        row = db.execute("SELECT id FROM files WHERE path=? AND deleted=0", (parent,)).fetchone()
        if row and row[0] != moving:
            raise Problem(409, "A file occupies a parent folder")
    row = db.execute("""SELECT id FROM files WHERE deleted=0 AND
                        substr(path,1,?)=? AND id IS NOT ? LIMIT 1""",
                     (len(path)+1, path + "/", moving)).fetchone()
    if row:
        raise Problem(409, "Files already exist inside that folder")


def register(db, path):
    ident = uuid.uuid4().hex
    db.execute("INSERT INTO files(id,path,seq) SELECT ?,?,COALESCE(MAX(seq),0)+1 FROM files",
               (ident, path))
    return ident


def touch(db, ident):
    db.execute("UPDATE files SET seq=(SELECT MAX(seq)+1 FROM files) WHERE id=?", (ident,))


def catalog(db, since):
    rows = db.execute("""SELECT f.id,f.path,f.deleted,COALESCE(n.head,b.head,0),f.seq
        FROM files f LEFT JOIN notes n ON n.path=f.path AND f.deleted=0
        LEFT JOIN blobs b ON b.id=f.id WHERE f.seq>? ORDER BY f.seq""", (since,))
    return dict(server=db.execute("SELECT id FROM identity").fetchone()[0],
                migrated=dict(db.execute("SELECT path,id FROM migrated_paths")) if since == 0 else {},
                files=[dict(id=i, path=p, deleted=bool(d), head=h, seq=s) for i,p,d,h,s in rows])



def wait_for_change(db, changes, since, identity, timeout=20):
    def changed():
        server, seq = db.execute("SELECT id,(SELECT COALESCE(MAX(seq),0) FROM files) FROM identity").fetchone()
        return server != identity or seq != since

    with changes:
        return changes.wait_for(changed, timeout)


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
    with db:
        db.execute("BEGIN IMMEDIATE")
        return apply_request(db, data)


def apply_request(db, data):
    path, base, ticket = (data.get(k) for k in ("path", "base", "ticket"))
    if not valid_path(path) or type(base) is not int or not 0 <= base < 2**63:
        raise Problem(400, "Invalid file path or revision")
    if not isinstance(ticket, str) or not re.fullmatch("[a-f0-9]{32}", ticket):
        raise Problem(400, "Invalid request ID")
    if data.get("server") != db.execute("SELECT id FROM identity").fetchone()[0]:
        raise Problem(409, "Server database identity changed")
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    prior = db.execute("SELECT digest,response FROM receipts WHERE ticket=?", (ticket,)).fetchone()
    if prior:
        legacy = hashlib.sha256(json.dumps([path, base, data.get("text")]).encode()).hexdigest()
        if prior[0] != digest and not (set(data) == {"path","base","ticket","server","text"} and prior[0] == legacy):
            raise Problem(409, "Request ID reused")
        result = json.loads(prior[1])
        if "blob" in result:
            raw = db.execute("SELECT bytes FROM contents WHERE hash=?", (result.pop("blob"),)).fetchone()[0]
            result["text"] = base64.b64encode(raw).decode()
        return result
    row = db.execute("SELECT id FROM files WHERE path=? AND deleted=0", (path,)).fetchone()
    ident = row[0] if row else None
    if data.get("id") and data["id"] != ident:
        raise Problem(409, "File moved, deleted or replaced. Refresh the file index.")
    binary = not path.lower().endswith(".md")
    op = data.get("op", "sync")
    if op in ("move", "delete"):
        if not ident or data.get("id") != ident:
            raise Problem(409, "Unknown file identity")
        if op == "move":
            target = data.get("to")
            if not valid_path(target) or binary == target.lower().endswith(".md"):
                raise Problem(400, "Move must preserve file type")
            if db.execute("SELECT 1 FROM files WHERE path=? AND deleted=0", (target,)).fetchone():
                raise Problem(409, "Move destination is occupied")
            check_destination(db, target, ident)
            db.execute("UPDATE files SET path=? WHERE id=?", (target, ident))
            if not binary:
                db.execute("UPDATE notes SET path=? WHERE path=?", (target,path))
                db.execute("UPDATE revisions SET path=? WHERE path=?",
                           (target,path))
        else:
            head = (db.execute("SELECT head FROM blobs WHERE id=?", (ident,)) if binary else
                    db.execute("SELECT head FROM notes WHERE path=?", (path,))).fetchone()[0]
            if base != head:
                raise Problem(409, "File changed before deletion")
            db.execute("UPDATE files SET deleted=1 WHERE id=?", (ident,))
            db.execute("DELETE FROM blobs WHERE id=?", (ident,))
            db.execute("DELETE FROM notes WHERE path=?", (path,))
            db.execute("DELETE FROM revisions WHERE path=?", (path,))
        touch(db, ident)
        result = dict(id=ident)
    elif op == "sync":
        if not ident:
            if base:
                raise Problem(409, "Unknown revision for this file")
            check_destination(db, path)
            ident = register(db, path)
        if binary:
            result = sync_blob(db, ident, data)
        else:
            result = sync_note(db, path, base, data)
        result["id"] = ident
    else:
        raise Problem(400, "Unknown operation")
    receipt = result.copy()
    if binary and "text" in receipt:
        raw = base64.b64decode(receipt.pop("text"))
        key = hashlib.sha256(raw).hexdigest()
        db.execute("INSERT OR IGNORE INTO contents VALUES(?,?)", (key,raw))
        receipt["blob"] = key
    db.execute("INSERT INTO receipts VALUES(?,?,?)", (ticket, digest, json.dumps(receipt)))
    return result


def sync_blob(db, ident, data):
    row = db.execute("SELECT head,content FROM blobs WHERE id=?", (ident,)).fetchone()
    head, content = row or (0, b"")
    local = data.get("text")
    if local is not None:
        if not isinstance(local, str) or len(local) > ((MAX_BINARY+2)//3)*4:
            raise Problem(413, "Attachment exceeds 16 MiB")
        try:
            incoming = base64.b64decode(local, validate=True)
        except (ValueError, binascii.Error):
            raise Problem(400, "Invalid attachment encoding")
        if len(incoming) > MAX_BINARY:
            raise Problem(413, "Attachment exceeds 16 MiB")
        if incoming != content and head != data["base"]:
            raise Problem(409, "Both copies changed. Rename the local copy to keep both.")
        if incoming != content or not row:
            head += 1
            content = incoming
            db.execute("INSERT OR REPLACE INTO blobs VALUES(?,?,?)", (ident,head,content))
            touch(db, ident)
    elif not row:
        raise Problem(409, "Attachment no longer exists")
    if local is not None and data.get("compact"):
        return dict(head=head, branch=head, same=True)
    return dict(head=head, branch=data["base"] if local is None else head,
                text=base64.b64encode(content).decode())


def sync_note(db, path, base, data):
    local = data.get("text")
    row = db.execute("SELECT head,next_id FROM notes WHERE path=?", (path,)).fetchone()
    head, first = row or (0, 1)
    current = snapshot(db, path, head)
    original = current if base == head else snapshot(db, path, base)
    if "patch" in data:
        patch = data["patch"]
        if (not isinstance(patch, list) or len(patch) != 3 or
                any(type(v) is not int for v in patch[:2]) or not isinstance(patch[2],str)
                or not 0 <= patch[0] <= patch[1] <= len(original[0])):
            raise Problem(400, "Invalid edit range")
        local = original[0][:patch[0]] + patch[2] + original[0][patch[1]:]
    if isinstance(local, str) and re.search(r"[\ud800-\udfff]", local):
        raise Problem(400, "Invalid Unicode text")
    if not isinstance(local,str) or len(local) > MAX_TEXT:
        raise Problem(413, "Note exceeds the character limit")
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
    if not row or head != row[0]:
        touch(db, db.execute("SELECT id FROM files WHERE path=? AND deleted=0", (path,)).fetchone()[0])
    if data.get("compact") and local == current[0]:
        return dict(head=head, branch=branch, same=True)
    return dict(head=head, branch=branch, text=current[0])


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
                if self.path in ("/v1/notes", "/v1/sync"):
                    raise Problem(426, "Upgrade Self-hosted Note Sync in this vault")
                if method == "GET" and re.fullmatch(r"/v2/files(?:\?since=[0-9]{1,18})?", self.path):
                    since = int(self.path.partition("=")[2] or "0")
                    result = catalog(db, since)
                    result["watch"] = hasattr(self.server, "changes")
                elif method == "GET" and (watch := re.fullmatch(
                        r"/v2/watch\?since=([0-9]{1,18})&server=([a-f0-9]{32})", self.path)):
                    changed = wait_for_change(db, self.server.changes, int(watch[1]), watch[2])
                    result = dict(changed=changed)
                elif (method, self.path) == ("POST", "/v2/sync"):
                    size = int(self.headers.get("Content-Length", "-1"))
                    if not 0 < size <= ((MAX_BINARY+2)//3)*4+8192:
                        raise Problem(413, "Invalid request size")
                    data = json.loads(self.rfile.read(size))
                    if not isinstance(data, dict):
                        raise Problem(400, "Expected JSON object")
                    result = sync(db, data)
                    if hasattr(self.server, "changes"):
                        with self.server.changes:
                            self.server.changes.notify_all()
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
        server.changes = threading.Condition()
        server.database, server.token = args.db, token.encode()
        print(f"Listening on {args.bind}:{server.server_port}", flush=True)
        server.serve_forever()
