const { MarkdownView, Notice, Plugin, PluginSettingTab, Setting, TFile } = require("obsidian");

function shareable(path) {
    return path.length <= 1024 && path.split("/").every(part =>
        part && !part.startsWith(".") && !/[\\:*?"<>|\x00-\x1f]/.test(part));
}

function markdown(path) { return path.toLowerCase().endsWith(".md"); }
function ticket() {
    return Array.from(crypto.getRandomValues(new Uint8Array(16)), n => n.toString(16).padStart(2, "0")).join("");
}
function encode(bytes) {
    const view = new Uint8Array(bytes);
    let raw = "";
    for (let i = 0; i < view.length; i += 32768) raw += String.fromCharCode(...view.subarray(i, i+32768));
    return btoa(raw);
}
async function signature(path, text) {
    if (markdown(path) || text === null) return text;
    const hash = await crypto.subtle.digest("SHA-256", Uint8Array.from(atob(text), c => c.charCodeAt(0)));
    return encode(hash);
}
function textPatch(before, after) {
    const a = Array.from(before), b = Array.from(after);
    let start = 0, end = a.length, tail = b.length;
    while (start < end && start < tail && a[start] === b[start]) start++;
    while (end > start && tail > start && a[end-1] === b[tail-1]) { end--; tail--; }
    return [start, end, b.slice(start, tail).join("")];
}

function patchEditor(editor, before, after) {
    let start = 0;
    while (start < before.length && start < after.length && before[start] === after[start]) start++;
    let end = before.length;
    let tail = after.length;
    while (end > start && tail > start && before[end - 1] === after[tail - 1]) {
        end--;
        tail--;
    }
    editor.replaceRange(after.slice(start, tail), editor.offsetToPos(start), editor.offsetToPos(end));
}

class Settings extends PluginSettingTab {
    display() {
        const plugin = this.plugin;
        const el = this.containerEl;
        el.empty();
        let url = plugin.state.url;
        let token = plugin.state.token;
        new Setting(el).setName("Server URL").addText(field => field.setValue(url).onChange(v => url = v.trim()));
        new Setting(el).setName("Access token").setDesc("Paste the SYNC_TOKEN value from the server, without quotes or a Bearer prefix.").addText(field => {
            field.inputEl.type = "password";
            field.setValue(token).onChange(v => token = v.trim());
        });
        new Setting(el).setName("Connect this vault")
            .setDesc("Shares visible notes and attachments with everyone using this server database.")
            .addButton(b => b.setButtonText("Connect").onClick(async () => {
                try {
                    const address = new URL(url);
                    if (address.protocol !== "https:" && !(address.protocol === "http:" &&
                        ["localhost", "127.0.0.1", "[::1]"].includes(address.hostname))) {
                        throw Error("Use HTTPS or a loopback HTTP address.");
                    }
                    if (address.username || address.password || address.search || address.hash || !token) {
                        throw Error("Enter a server address and access token.");
                    }
                    if (plugin.busy) throw Error("A sync is running. Try again shortly.");
                    Object.assign(plugin.state, {url: url.replace(/\/+$/, ""), token});
                    plugin.retryAt = 0;
                    plugin.backoff = 0;
                    await plugin.persist();
                    plugin.tick();
                } catch (err) { new Notice(err.message); }
            }));
    }
    constructor(app, plugin) {
        super(app, plugin);
        this.plugin = plugin;
    }
}

module.exports = class NoteSync extends Plugin {
    async onload() {
        this.state = Object.assign({url: "", token: "", server: "", notes: {}, pending: null}, await this.loadData());
        this.state.notes = Object.assign(Object.create(null), this.state.notes);
        this.state.moves = Object.assign(Object.create(null), this.state.moves);
        this.state.deletes = Object.assign(Object.create(null), this.state.deletes);
        this.catalog = new Map();
        this.cursor = 0;
        this.writes = Promise.resolve();
        this.dirty = new Set();
        this.errors = new Map();
        this.rejected = new Map();
        this.status = this.addStatusBarItem();
        this.status.setText("Sync · disconnected");
        this.addSettingTab(new Settings(this.app, this));
        this.addCommand({id: "show-status", name: "Show sync status", callback: () =>
            new Notice([this.status.getText(), ...this.errors.values()].join("\n"), 10000)});
        this.app.workspace.onLayoutReady(() => {
            if (this.stopped) return;
            const mark = file => {
                if (file instanceof TFile && shareable(file.path)) this.dirty.add(file.path);
            };
            this.app.vault.getFiles().forEach(mark);
            for (const [path, record] of Object.entries(this.state.notes)) {
                if (record[2] && !this.state.moves[path] && !this.app.vault.getAbstractFileByPath(path)) {
                    this.state.deletes[path] = true;
                }
            }
            for (const event of ["modify", "create"]) {
                this.registerEvent(this.app.vault.on(event, mark));
            }
            this.registerEvent(this.app.vault.on("rename", (file, old) => {
                this.recordMove(old, file.path);
                if (file instanceof TFile) mark(file);
                else this.app.vault.getFiles().filter(f => f.path.startsWith(file.path + "/")).forEach(mark);
            }));
            this.registerEvent(this.app.vault.on("delete", file => this.recordMove(file.path, null)));
            this.registerEvent(this.app.workspace.on("editor-change", (_, info) => mark(info.file)));
            this.registerInterval(window.setInterval(() => this.tick(), 400));
            this.tick();
        });
    }
    onunload() { this.stopped = true; }
    persist() {
        const snapshot = JSON.parse(JSON.stringify(this.state));
        this.writes = this.writes.catch(() => {}).then(() => this.saveData(snapshot));
        return this.writes;
    }
    recordMove(old, dest) {
        if (this.applying === old) return;
        if (shareable(old)) this.dirty.add(old);
        const paths = new Set([...Object.keys(this.state.notes), this.state.pending?.request.path].filter(Boolean));
        for (const origin of paths) {
            const current = this.state.moves[origin] || origin;
            if (current !== old && !current.startsWith(old + "/")) continue;
            const target = dest && dest + current.slice(old.length);
            if (target && shareable(target) && markdown(target) === markdown(origin)) {
                this.state.moves[origin] = target;
                delete this.state.deletes[origin];
            } else {
                delete this.state.moves[origin];
                this.state.deletes[origin] = true;
            }
            this.dirty.add(origin);
        }
        this.persist().catch(err => this.status.setText("Sync · " + err.message));
    }
    async folders(path) {
        const parts = path.split("/");
        for (let i = 1; i < parts.length; i++) {
            const folder = parts.slice(0, i).join("/");
            if (!this.app.vault.getAbstractFileByPath(folder)) await this.app.vault.createFolder(folder);
        }
    }
    async api(path, body) {
        const { requestUrl } = require("obsidian");
        const result = await requestUrl({url: this.state.url + path, method: body ? "POST" : "GET",
            headers: {Authorization: "Bearer " + this.state.token}, contentType: "application/json",
            body: body ? JSON.stringify(body) : undefined, throw: false});
        if (this.stopped) throw Error("Sync stopped");
        if (result.status !== 200) {
            const err = Error(result.status === 401
                ? "Access denied. Check the server URL and paste the server’s SYNC_TOKEN in plugin settings."
                : result.json.error || "Server error");
            err.status = result.status;
            throw err;
        }
        return result.json;
    }
    editor(path) {
        return this.app.workspace.getLeavesOfType("markdown").map(leaf => leaf.view)
            .find(view => view instanceof MarkdownView && view.file?.path === path && view.getMode() === "source")?.editor;
    }
    async read(path) {
        const editor = this.editor(path);
        if (editor) return editor.getValue();
        const file = this.app.vault.getAbstractFileByPath(path);
        if (!file) return null;
        if (!(file instanceof TFile)) throw Error("A folder occupies this note path");
        if (markdown(path)) return this.app.vault.read(file);
        if (file.stat?.size > 16 * 1024 * 1024) {
            const err = Error("Attachment exceeds 16 MiB");
            err.status = 413;
            throw err;
        }
        return encode(await this.app.vault.readBinary(file));
    }
    async install(path, before, after) {
        const vault = this.app.vault;
        const editor = this.editor(path);
        if (editor) {
            if (editor.getValue() !== before) return false;
            if (after !== before) patchEditor(editor, before, after);
            return true;
        }
        const file = vault.getAbstractFileByPath(path);
        if (file === null && before === null) {
            await this.folders(path);
            if (markdown(path)) await vault.create(path, after);
            else await vault.createBinary(path, Uint8Array.from(atob(after), c => c.charCodeAt(0)).buffer);
            return true;
        }
        if (!(file instanceof TFile)) return false;
        if (after === before) return (await this.read(path)) === before;
        if (!markdown(path)) {
            if (await this.read(path) !== before) return false;
            await vault.modifyBinary(file, Uint8Array.from(atob(after), c => c.charCodeAt(0)).buffer);
            return true;
        }
        let applied = false;
        await vault.process(file, current => {
            applied = !this.editor(path) && current === before;
            return applied ? after : current;
        });
        return applied;
    }
    async finish() {
        const pending = this.state.pending;
        const {path, op} = pending.request;
        let response = pending.response;
        if (!response) {
            response = await this.api("/v2/sync", pending.request);
            pending.response = response;
            await this.persist();
        }
        if (op === "move" || op === "delete") {
            if (op === "move") this.relocate(path, pending.request.to);
            else {
                delete this.state.notes[path];
                delete this.state.deletes[path];
                this.dirty.add(path);
            }
        } else {
            const current = await this.read(path);
            const merged = response.same ? pending.before : response.text;
            const applied = current === merged || (current === pending.before &&
                !this.state.moves[path] && !this.state.deletes[path] &&
                await this.install(path, pending.before, merged));
            const id = response.id || this.state.notes[path]?.[2] || this.remotePaths.get(path)?.id;
            this.state.notes[path] = applied ? [response.head, await signature(path, merged), id] :
                [response.branch, await signature(path, pending.before ?? (markdown(path) ? this.state.notes[path]?.[1] ?? "" : "")), id];
            this.dirty.add(path);
        }
        this.state.pending = null;
        await this.persist();
        this.errors.delete(path);
    }
    relocate(path, target) {
        const state = this.state;
        const next = state.moves[path];
        state.notes[target] = state.notes[path];
        delete state.notes[path];
        delete state.moves[path];
        if (next && next !== target) state.moves[target] = next;
        if (state.deletes[path]) {
            state.deletes[target] = true;
            delete state.deletes[path];
        }
        this.dirty.add(target);
        this.dirty.add(path);
    }
    async submit(request, before) {
        this.state.pending = {before, request: {...request, server: this.state.server, ticket: ticket()}};
        await this.persist();
        await this.finish();
    }
    async reconcile(path, record) {
        const [base, previous, id] = record;
        const remote = this.catalog.get(id);
        if (!remote) throw Error("Server file identity is missing");
        const vault = this.app.vault;
        const target = this.state.moves[path];
        if (remote.deleted) {
            const local = target || path;
            const file = vault.getAbstractFileByPath(local);
            if (file instanceof TFile && !target && await signature(local, await this.read(local)) === previous) {
                this.applying = local;
                try { await vault.trash(file, false); } finally { this.applying = null; }
            }
            delete this.state.notes[path];
            delete this.state.moves[path];
            delete this.state.deletes[path];
            this.dirty.add(local);
            await this.persist();
        } else if (remote.path !== path) {
            if (target && target !== remote.path) throw Error("Two different moves. Move your copy to " + remote.path);
            const existing = vault.getAbstractFileByPath(path);
            const dest = vault.getAbstractFileByPath(remote.path);
            if (existing && !(existing instanceof TFile)) throw Error("A folder occupies the original file path");
            if (existing && dest && dest !== existing) throw Error("Move destination already exists locally");
            if (existing) {
                await this.folders(remote.path);
                this.applying = path;
                try { await vault.rename(existing, remote.path); } finally { this.applying = null; }
            } else if (dest && !target && await signature(remote.path, await this.read(remote.path)) !== previous) {
                throw Error("Move destination contains a different file");
            }
            delete this.state.deletes[path];
            this.relocate(path, remote.path);
            await this.persist();
        } else if (target && target !== path) {
            if (!markdown(path) && base !== remote.head && await signature(target, await this.read(target)) !== previous) {
                // Publishing a locally renamed, conflicting attachment preserves both versions.
                delete this.state.moves[path];
                this.dirty.add(path);
                this.dirty.add(target);
                await this.persist();
                return;
            }
            await this.submit({op: "move", id, path, to: target, base}, null);
        } else if (this.state.deletes[path]) {
            if (base === remote.head) await this.submit({op: "delete", id, path, base}, null);
            else {
                // An unseen remote edit wins over a stale deletion.
                delete this.state.deletes[path];
                await this.persist();
                this.dirty.add(path);
            }
        }
    }
    async watch() {
        if (!this.canWatch || this.watching || this.stopped || Date.now() < (this.watchRetry || 0)) return;
        this.watching = true;
        try {
            await this.api("/v2/watch?since=" + this.cursor + "&server=" + this.state.server);
        } catch {
            this.watchRetry = Date.now() + 15000;
        } finally {
            this.watching = false;
            if (!this.stopped) this.tick();
        }
    }
    async tick() {
        if (Date.now() < (this.retryAt || 0) || this.busy || this.stopped || !this.state.url || !this.state.token) return;
        if (this.watching && !this.dirty.size && !this.state.pending &&
            !Object.keys(this.state.moves).length && !Object.keys(this.state.deletes).length) return;
        this.busy = true;
        try {
            const index = await this.api("/v2/files?since=" + this.cursor);
            if (this.state.server && index.server !== this.state.server) throw Error("Server database identity changed");
            this.state.server = index.server;
            this.canWatch = index.watch;
            for (const entry of index.files) {
                if (!shareable(entry.path)) throw Error("Unsupported server file path");
                this.catalog.set(entry.id, entry);
                this.cursor = Math.max(this.cursor, entry.seq);
                this.dirty.add(entry.path);
            }
            this.remotePaths = new Map([...this.catalog.values()].filter(e => !e.deleted).map(e => [e.path,e]));
            for (const [path, id] of Object.entries(index.migrated || {})) {
                const record = this.state.notes[path];
                if (record && !record[2]) record[2] = id;
            }
            // Finish a previous transaction before interpreting an index that may predate it.
            if (this.state.pending) {
                try { await this.finish(); }
                catch (err) {
                    if (![400,409,413].includes(err.status)) throw err;
                    this.dirty.add(this.state.pending.request.path);
                    this.state.pending = null;
                    await this.persist();
                }
                return;
            }
            const blocked = new Set();
            for (const [path, record] of Object.entries(this.state.notes)) {
                const id = record[2];
                if (!id) {
                    const remote = this.remotePaths.get(path);
                    if (remote) record[2] = remote.id;
                    else continue;
                }
                const remote = this.catalog.get(record[2]);
                if (remote && !remote.deleted && remote.path === path && !this.state.moves[path] && !this.state.deletes[path]) continue;
                if (this.state.moves[path] === path) {
                    delete this.state.moves[path];
                    this.dirty.add(path);
                }
                try {
                    await this.reconcile(path, record);
                    this.errors.delete(path);
                } catch (err) {
                    if (this.state.pending && ![400,409,413].includes(err.status)) throw err;
                    this.state.pending = null;
                    await this.persist();
                    this.errors.set(path, path + " — " + err.message);
                }
                blocked.add(path);
                if (remote) blocked.add(remote.path);
                if (this.state.moves[path]) blocked.add(this.state.moves[path]);
                // Resume with fresh server metadata after any lifecycle operation.
                if (!this.errors.has(path)) return;
            }
            const paths = new Set([...this.dirty].filter(path => !blocked.has(path)));
            const ordered = [...paths];
            const active = this.app.workspace.getActiveFile()?.path;
            if (active && paths.has(active)) ordered.unshift(active);
            for (const path of new Set(ordered)) {
                if (this.stopped) return;
                if (!shareable(path) || this.state.moves[path] || this.state.deletes[path] ||
                    Object.values(this.state.moves).includes(path)) continue;
                this.dirty.delete(path);
                try {
                    const before = await this.read(path);
                    const record = this.state.notes[path];
                    const remote = this.remotePaths.get(path);
                    const lastError = this.rejected.get(path);
                    if (lastError && lastError.text === before && lastError.seq === remote?.seq) continue;
                    this.errors.delete(path);
                    this.rejected.delete(path);
                    if (before === null && !remote) continue;
                    const unchanged = record && await signature(path, before) === record[1];
                    if (unchanged && record[0] === remote?.head) continue;
                    const request = {path, compact: before !== null, id: remote?.id, base: record?.[0] || 0};
                    if (markdown(path) && record) request.patch = textPatch(record[1], before ?? record[1]);
                    else if (markdown(path)) request.text = before ?? "";
                    else request.text = unchanged ? null : before;
                    await this.submit(request, before);
                } catch (err) {
                    if (![400, 409, 413].includes(err.status)) {
                        this.dirty.add(path);
                        throw err;
                    }
                    this.rejected.set(path, {text: this.state.pending?.before, seq: this.remotePaths.get(path)?.seq});
                    this.errors.set(path, path + " — " + err.message);
                    this.state.pending = null;
                    await this.persist();
                }
            }
            this.watch();
            this.backoff = 0;
            this.status.setText(this.errors.size ? "Sync · " + this.errors.size + " need attention" : "Sync · connected");
        } catch (err) {
            this.backoff = Math.min(15000, (this.backoff || 500) * 2);
            this.retryAt = Date.now() + this.backoff;
            this.status.setText("Sync · " + err.message);
        }
        finally { this.busy = false; }
    }
};
