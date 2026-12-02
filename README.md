# Self-hosted Note Sync for Obsidian

Two people can open the same Markdown note in their own vaults and edit it. The plugin checks your server every 400 ms while Obsidian is running. Each device keeps ordinary Markdown files, so you can close the app, work offline and reconnect later. One server database represents one shared vault.

## Try it on one computer

Use two test vaults for the first run. Connecting a vault shares all supported Markdown notes in it.

1. From the project directory, start the server with Python 3. The server uses the standard library and listens on loopback by default. Keep the generated token for both clients and future restarts.

   ```bash
   export SYNC_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
   printf '%s\n' "$SYNC_TOKEN"
   python3 server.py --db notes.sqlite3
   ```

2. In each vault, create the directory `.obsidian/plugins/obsidian-self-sync/` and copy `plugin/main.js` and `plugin/manifest.json` into it. Reload Obsidian and enable **Self-hosted Note Sync** under **Settings → Community plugins**. The plugin ships as runnable JavaScript. [Obsidian plugin installation layout](https://docs.obsidian.md/Plugins/Getting+started/Build+a+plugin)

3. Open the plugin settings in each vault. Enter `http://127.0.0.1:8765` and the same access token, then select **Connect**. Start with an empty second vault to download the first vault's notes.

4. Create a note in the first vault. Once it appears in the second vault, open both copies. Add a heading on one side and a sentence on the other. To try offline reconciliation, stop the server, edit both copies and restart it with the same token and database. Both edits should appear in both vaults. The command **Show sync status** lists notes needing attention.

## If Obsidian says “Invalid access token”

For a previously connected vault on the server computer, stop the running server and restart it from the project directory using its saved credential. This option checks that the vault is paired with the specified database and reads the token directly from the plugin settings.

```bash
python3 server.py --db notes.sqlite3 --token-from-vault "/path/to/your/vault"
```

By default the server reads `SYNC_TOKEN` when it starts. Running the token generation command again produces a different value. If you started the server from the quick-start shell and still have that shell open, stop the server with Ctrl+C, then run the following in that same shell. This displays the current value locally and restarts the server using it.

```bash
printf '%s\n' "$SYNC_TOKEN"
python3 server.py --db notes.sqlite3
```

Paste only the displayed value into **Access token** in each vault and click **Connect**. If the variable is empty and you have lost the previous token, generate one using step 1 and enter it on every device. Restart with the same database path to keep your notes. For a managed service, use the token from its service configuration. If the values already match, check the server URL and confirm that your reverse proxy forwards the Authorization header.

## Run on another host

Run the same Python command on the host with a persistent database path. Put an HTTPS reverse proxy in front of the loopback listener and use its HTTPS URL on each device. For example, a Caddy site block with `reverse_proxy 127.0.0.1:8765` forwards requests to the server. Set the proxy request body limit to at least 3.1 MB if you configure one. Keep the process running with your host's service manager.

Everyone with the token has read and write access to this vault. The server can read note contents. The plugin keeps the token, acknowledged text and pending request in its local plugin data. Back up the live database using SQLite's backup command, such as `sqlite3 notes.sqlite3 ".backup 'notes-backup.sqlite3'"`. The database includes note history and the identity that clients recognize on reconnect.

## How edits merge

Each upload includes the revision the device last saw. The server compares the submitted text with that revision, tracks character identities and applies the edits to the current note inside one SQLite transaction. Simultaneous insertions at the same position use server arrival order. If two people replace the same phrase, both replacements may appear together and need editing.

The plugin saves a request ID before uploading. If the reply gets lost, a retry retrieves the same result. If you keep typing during an upload, the server also retains the revision corresponding to the text you sent, so the next upload can reconcile those extra keystrokes.

When two nonempty notes already differ at first connection, sync pauses for that path. To keep both versions, move the local note to a new unused name. The plugin can then upload it and download the remote original.

## Prototype limits

- Supported files are visible Markdown notes up to 256,000 Unicode characters. Attachments, canvases and hidden folders are outside the sync scope.
- Renaming publishes a note under its new path. The original stays on the server. File deletions are local.
- Updates use polling and whole-note snapshots. Latency depends on the network, vault size and queued changes. The server retains revisions and request receipts indefinitely, so disk usage grows with editing activity.
- Shared cursors, collaborator presence, per-user permissions and end-to-end encryption are future work.

## Run the tests

```bash
python3 -m unittest discover -s tests -v
node tests/plugin.cjs
```

The integration test uses Node 20+, two simulated Obsidian vaults and the real Python HTTP handler over byte streams. It exercises lost replies, edits during recovery and plugin restart. A two-device trial in Obsidian is still needed to measure typing latency and verify editor behavior.
