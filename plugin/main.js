const { MarkdownView, Notice, Plugin, PluginSettingTab, Setting, TFile } = require("obsidian");

function shareable(path) {
    return path.toLowerCase().endsWith(".md") && path.split("/").every(part =>
        part && !part.startsWith(".") && !/[\\:*?"<>|\x00-\x1f]/.test(part));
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
            .setDesc("Shares supported Markdown notes with everyone using this server database.")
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
            this.app.vault.getMarkdownFiles().forEach(mark);
            for (const event of ["modify", "create", "rename"]) {
                this.registerEvent(this.app.vault.on(event, mark));
            }
            this.registerEvent(this.app.workspace.on("editor-change", (_, info) => mark(info.file)));
            this.registerInterval(window.setInterval(() => this.tick(), 400));
            this.tick();
        });
    }
    onunload() { this.stopped = true; }
    persist() { return this.saveData(this.state); }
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
        return this.app.vault.read(file);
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
            const parts = path.split("/");
            for (let i = 1; i < parts.length; i++) {
                const folder = parts.slice(0, i).join("/");
                if (!vault.getAbstractFileByPath(folder)) await vault.createFolder(folder);
            }
            await vault.create(path, after);
            return true;
        }
        if (!(file instanceof TFile)) return false;
        if (after === before) return (await this.read(path)) === before;
        let applied = false;
        await vault.process(file, current => {
            applied = !this.editor(path) && current === before;
            return applied ? after : current;
        });
        return applied;
    }
    async finish() {
        const pending = this.state.pending;
        const {path, text} = pending.request;
        let response = pending.response;
        if (!response) {
            response = await this.api("/v1/sync", pending.request);
            pending.response = response;
            await this.persist();
        }
        const current = await this.read(path);
        const applied = current === response.text ||
            (current === pending.before && await this.install(path, pending.before, response.text));
        this.state.notes[path] = applied ? [response.head, response.text] : [response.branch, text];
        this.state.pending = null;
        await this.persist();
        this.dirty.add(path);
        this.errors.delete(path);
    }
    async tick() {
        if (Date.now() < (this.retryAt || 0) || this.busy || this.stopped || !this.state.url || !this.state.token) return;
        this.busy = true;
        try {
            const index = await this.api("/v1/notes");
            if (this.state.server && index.server !== this.state.server) throw Error("Server database identity changed");
            this.state.server = index.server;
            const paths = new Set([...this.dirty, ...Object.keys(index.notes).filter(path =>
                index.notes[path] !== this.state.notes[path]?.[0])]);
            if (this.state.pending) paths.add(this.state.pending.request.path);
            const ordered = [...paths];
            const active = this.app.workspace.getActiveFile()?.path;
            if (active && paths.has(active)) ordered.unshift(active);
            if (this.state.pending) ordered.unshift(this.state.pending.request.path);
            for (const path of new Set(ordered)) {
                if (this.stopped) return;
                if (!shareable(path)) continue;
                this.dirty.delete(path);
                try {
                    if (!this.state.pending) {
                        const before = await this.read(path);
                        const record = this.state.notes[path];
                        const lastError = this.rejected.get(path);
                        if (lastError && lastError.text === before && lastError.head === index.notes[path]) continue;
                        this.errors.delete(path);
                        this.rejected.delete(path);
                        if (before === null && (record || !index.notes[path])) continue;
                        if (record && record[0] === index.notes[path] && before === record[1]) continue;
                        this.state.pending = {before, request: {path, server: index.server, base: record?.[0] || 0,
                            text: before ?? "", ticket: Array.from(crypto.getRandomValues(new Uint8Array(16)),
                                n => n.toString(16).padStart(2, "0")).join("")}};
                        await this.persist();
                    }
                    await this.finish();
                } catch (err) {
                    this.dirty.add(path);
                    if (![400, 409, 413].includes(err.status)) throw err;
                    this.rejected.set(path, {text: this.state.pending?.before, head: index.notes[path]});
                    this.errors.set(path, path + " — " + err.message);
                    this.state.pending = null;
                    await this.persist();
                }
            }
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
