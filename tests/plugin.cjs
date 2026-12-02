// Integration harness for the plugin's sync loop. Run with Node 20+ and Python 3.
const assert = require("node:assert/strict");
const {spawnSync} = require("node:child_process");
let database;
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const Module = require("node:module");
const {test} = require("node:test");

class TFile { constructor(path) { this.path = path; } }
class Plugin {
    async loadData() { return this.saved; }
    async saveData(value) { this.saved = structuredClone(value); }
    addSettingTab() {}
    addCommand() {}
    addStatusBarItem() { return {setText: value => this.message = value}; }
}
let dropReply = false;
async function requestUrl(options) {
    const body = options.body || "";
    const headers = Object.entries(options.headers || {}).map(([key, value]) => key + ": " + value);
    const lines = [options.method + " " + new URL(options.url).pathname + " HTTP/1.0", ...headers,
        "Content-Length: " + Buffer.byteLength(body), "", body];
    const requestFile = path.join(path.dirname(database), "request");
    fs.writeFileSync(requestFile, lines.join("\r\n"));
    const proc = spawnSync("python3", [path.join(__dirname, "http_bridge.py"), database, requestFile],
        {timeout: 5000, encoding: "utf8"});
    assert.equal(proc.status, 0, proc.stderr);
    const [responseHeaders, payload] = proc.stdout.split("\r\n\r\n");
    const status = Number(responseHeaders.split(" ")[1]);
    const json = JSON.parse(payload);
    if (dropReply && options.method === "POST" && status === 200) {
        dropReply = false;
        throw Error("Lost reply");
    }
    return {status, json};
}
const original = Module._load;
Module._load = function(name, ...args) {
    if (name === "obsidian") return {TFile, Plugin, PluginSettingTab: class {}, requestUrl};
    return original.call(this, name, ...args);
};
const Sync = require("../plugin/main.js");

async function client(url, files, saved) {
    const plugin = new Sync();
    plugin.saved = saved;
    const vault = {
        getAbstractFileByPath: p => files.has(p) ? new TFile(p) : null,
        read: file => files.get(file.path),
        process: (file, fn) => files.set(file.path, fn(files.get(file.path))),
        createFolder: () => {},
        readBinary: file => Uint8Array.from(files.get(file.path)).buffer,
        createBinary: (p, bytes) => files.set(p, Buffer.from(bytes)),
        modifyBinary: (file, bytes) => files.set(file.path, Buffer.from(bytes)),
        rename: (file, to) => {
            assert.ok(!files.has(to));
            files.set(to, files.get(file.path));
            files.delete(file.path);
        },
        trash: file => files.delete(file.path),
        create: (p, text) => files.set(p, text)
    };
    plugin.app = {vault, workspace: {getActiveFile: () => null, getLeavesOfType: () => [], onLayoutReady: () => {}}};
    await plugin.onload();
    Object.assign(plugin.state, {url, token: "integration-test-token-123456"});
    plugin.dirty = new Set(files.keys());
    return plugin;
}

test("two vaults converge across offline edits, a lost acknowledgement and a client restart", async t => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "self-sync-"));
    database = path.join(dir, "test.db");
    t.after(() => fs.rmSync(dir, {recursive: true}));
    const url = "http://localhost";
    assert.equal((await requestUrl({url: url + "/v1/notes", method: "GET"})).status, 401);
    const p = "nested/hello.md";
    const a = new Map([[p, "hello world"]]);
    const b = new Map();
    const alice = await client(url, a);
    let bob = await client(url, b);
    await alice.tick();
    await bob.tick();
    assert.equal(b.get(p), "hello world");
    a.set(p, "hello brave world");
    alice.dirty.add(p);
    await alice.tick();
    b.set(p, "hello world!");
    bob.dirty.add(p);
    dropReply = true;
    await bob.tick();
    assert.match(bob.message, /Lost reply/);
    b.set(p, "hello world!!");
    bob = await client(url, b, bob.saved);
    await bob.tick();
    await bob.tick();
    await alice.tick();
    assert.equal(b.get(p), "hello brave world!!");
    assert.equal(a.get(p), b.get(p));
});

test("attachments, offline moves and trash converge across two vaults", async t => {
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "self-sync-"));
    database = path.join(dir, "test.db");
    t.after(() => fs.rmSync(dir, {recursive: true}));
    const bytes = Buffer.from([0, 255, 1, 28]);
    const a = new Map([["images/a.png",bytes], ["note.md","v1"]]), b = new Map();
    const alice = await client("http://localhost", a);
    let bob = await client("http://localhost", b);
    async function settle() {
        for (let i=0; i<4; i++) { await alice.tick(); await bob.tick(); }
        assert.equal(alice.message, "Sync · connected");
        assert.equal(bob.message, "Sync · connected");
    }
    await settle();
    assert.deepEqual(b.get("images/a.png"), bytes);
    const imageId = alice.state.notes["images/a.png"][2];
    a.set("new/b.png", a.get("images/a.png"));
    a.delete("images/a.png");
    alice.recordMove("images/a.png", "new/b.png");
    await settle();
    assert.deepEqual(b.get("new/b.png"), bytes);
    assert.equal(b.has("images/a.png"), false);
    assert.equal(bob.state.notes["new/b.png"][2], imageId);
    a.delete("new/b.png");
    alice.recordMove("new/b.png", null);
    await settle();
    assert.equal(b.has("new/b.png"), false);
    // A device edits while the other deletes. Preserve the offline edit.
    a.delete("note.md");
    alice.recordMove("note.md", null);
    await alice.tick();
    b.set("note.md", "offline draft");
    bob = await client("http://localhost", b, bob.saved);
    await settle();
    assert.equal(a.get("note.md"), "offline draft");
    assert.equal(b.get("note.md"), "offline draft");
    // A simultaneous binary replacement pauses until the local copy gets a new name.
    a.set("a.canvas", Buffer.from("initial"));
    alice.dirty.add("a.canvas");
    await settle();
    a.set("a.canvas", Buffer.from("left"));
    b.set("a.canvas", Buffer.from("right"));
    alice.dirty.add("a.canvas");
    bob.dirty.add("a.canvas");
    await alice.tick();
    await bob.tick();
    assert.equal(bob.errors.size, 1);
    assert.deepEqual(b.get("a.canvas"), Buffer.from("right"));
    b.set("right.canvas", b.get("a.canvas"));
    b.delete("a.canvas");
    bob.recordMove("a.canvas", "right.canvas");
    await settle();
    assert.deepEqual(a.get("right.canvas"), Buffer.from("right"));
    assert.deepEqual(b.get("a.canvas"), Buffer.from("left"));
});
