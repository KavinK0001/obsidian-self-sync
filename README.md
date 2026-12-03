# Self-hosted Note Sync for Obsidian

Two people can open the same Markdown note in their own vaults and edit it. The server wakes connected devices when files change. The plugin batches local edits on a 400 ms timer and fetches only file entries that changed since its last check. Each device keeps ordinary Markdown files, so you can close the app, work offline and reconnect later. One server database represents one shared vault.

## Deploy the published image with Dockge

The **Publish sync image** GitHub Actions workflow tests the server, starts a test container, then publishes AMD64 and ARM64 images to GitHub Container Registry. Pushing the workflow or a change to the image sources on `main` triggers it. To rerun it, select **Actions → Publish sync image → Run workflow** on `main`. The workflow uses GitHub’s built-in token.

1. Wait for the publish job to succeed. For anonymous pulls, open the image under **GitHub profile → Packages → obsidian-self-sync → Package settings** and set the package visibility to public. For a private image, configure Dockge’s registry credentials for `ghcr.io` with your GitHub username and a classic token with `read:packages`.
2. In Dockge, select **+ Compose**, name the stack `obsidian-self-sync`, and paste the contents of [compose.dockge.yaml](compose.dockge.yaml) into the Compose editor.
3. In the stack’s **.env** editor, add `SYNC_TOKEN=your-token`. For a fresh database, generate a value with `openssl rand -hex 32`. For a previously paired vault, import its database before starting the stack and reuse its sync token. Use the same stack name for the import and deployment so both use the same named volume.
4. Click **Deploy**. On the home server, run `tailscale serve --bg http://127.0.0.1:8765` and enter the printed HTTPS URL and sync token in the laptop and phone plugins. Connect the laptop first, then the empty phone vault.
5. To install a later build, use Dockge’s **Update** action. To deploy a specific build, replace `latest` with `sha-<full commit SHA>`.

## Run on a home server with Docker Compose

Use a checkout containing `compose.yaml`. Run the commands below from that directory on your home server with Docker Engine and the Compose plugin installed. The container runs the Python server as an unprivileged user and stores its SQLite database in the `sync-data` named volume.

**Fresh vault.** Create the token file once. The subshell protects an existing `.env` from being overwritten.

```bash
(umask 077; set -C; printf 'SYNC_TOKEN=%s\n' "$(openssl rand -hex 32)" > .env)
```

**Existing server.** To keep an already-paired vault, create a private `.env` containing `SYNC_TOKEN=your-existing-token`. Stop the old server, take a consistent SQLite backup, and transfer the backup to the Compose directory as `transfer.sqlite3`. For example, on the old host run `sqlite3 notes.sqlite3 ".backup 'transfer.sqlite3'"`. Before the first Compose startup, import it into the new volume. The command uses exclusive creation so it fails if the volume already contains a database.

```bash
docker compose build
docker compose run --rm --no-deps -T sync python -c 'import shutil, sys; f = open("/data/notes.sqlite3", "xb"); shutil.copyfileobj(sys.stdin.buffer, f); f.close()' < transfer.sqlite3
```

**Start and connect.** For either setup, run:

```bash
docker compose up -d --build --wait
docker compose ps
tailscale serve --bg http://127.0.0.1:8765
```

Compose publishes port 8765 on the home server’s loopback interface. Tailscale Serve on the host gives your devices a private HTTPS URL. Enter that URL and the value of `SYNC_TOKEN` in the Obsidian plugin on your laptop. Once the laptop finishes uploading, connect an empty vault on your phone using the same settings. Keep the home server online while devices sync.

Use `docker compose logs --tail=50 sync` for startup errors. Rebuild after updating the checkout with `docker compose up -d --build --wait`. Running `docker compose down` keeps the database volume. The `-v` flag deletes it. Keep using the same Compose project name or directory so future deployments find that volume.

## Try it on one computer

Use two test vaults for the first run. Connecting a vault shares its visible notes, canvases and attachments with everyone using the same server token.

1. From the project directory, start the server with Python 3. The server uses the standard library and listens on loopback by default. Keep the generated token for both clients and future restarts.

   ```bash
   export SYNC_TOKEN="$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')"
   printf '%s\n' "$SYNC_TOKEN"
   python3 server.py --db notes.sqlite3
   ```

2. In each vault, create the directory `.obsidian/plugins/obsidian-self-sync/` and copy `plugin/main.js` and `plugin/manifest.json` into it. Reload Obsidian and enable **Self-hosted Note Sync** under **Settings → Community plugins**. The plugin ships as runnable JavaScript. [Obsidian plugin installation layout](https://docs.obsidian.md/Plugins/Getting+started/Build+a+plugin)

3. Open the plugin settings in each vault. Enter `http://127.0.0.1:8765` and the same access token, then select **Connect**. Start with an empty second vault to download the first vault's notes.

4. Create a note in the first vault. Once it appears in the second vault, open both copies. Add a heading on one side and a sentence on the other. To try offline reconciliation, stop the server, edit both copies and restart it with the same token and database. Both edits should appear in both vaults. The command **Show sync status** lists notes needing attention.

## Upgrade an existing vault to 0.2

1. Back up your vaults and database. With the server stopped, you can use `sqlite3 notes.sqlite3 ".backup 'before-0.2.sqlite3'"`.
2. Disable the plugin in each vault. Copy the new `plugin/main.js` and `plugin/manifest.json` over the installed files. Keep each vault’s `data.json`, which contains its token, sync state and any request awaiting acknowledgement.
3. Restart the updated server with the same database and token (or the same `--token-from-vault` command). It assigns stable file IDs to existing notes. Enable the updated plugin on each device. Older clients receive an upgrade message.
4. Try moving a small image into a subfolder and then deleting it. Check the second vault after each action. A propagated deletion of an unchanged file moves the local copy into Obsidian’s vault trash.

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

Run the same Python command on the host with a persistent database path. Put an HTTPS reverse proxy in front of the loopback listener and use its HTTPS URL on each device. For example, a Caddy site block with `reverse_proxy 127.0.0.1:8765` forwards requests to the server. Set the proxy request body limit to at least 23 MB if you configure one. Keep the process running with your host's service manager.

Everyone with the token has read and write access to this vault. The server can read note contents. The plugin keeps the token, acknowledged text, attachment checksums and pending request in its local plugin data. Back up the live database using SQLite's backup command, such as `sqlite3 notes.sqlite3 ".backup 'notes-backup.sqlite3'"`. The database includes note history and the identity that clients recognize on reconnect.

## How edits merge

Each upload includes the revision the device last saw. The server compares the submitted text with that revision, tracks character identities and applies the edits to the current note inside one SQLite transaction. Simultaneous insertions at the same position use server arrival order. If two people replace the same phrase, both replacements may appear together and need editing.

The plugin saves a request ID before uploading. If the reply gets lost, a retry retrieves the same result. If you keep typing during an upload, the server also retains the revision corresponding to the text you sent, so the next upload can reconcile those extra keystrokes.

When two nonempty notes already differ at first connection, sync pauses for that path. To keep both versions, move the local note to a new unused name. The plugin can then upload it and download the remote original.

## Files, moves and conflicts

- Markdown supports character-level merging for notes up to 256,000 Unicode characters. An edit to a known note uploads the replacement text and its range. A conflicting merge can return the full merged note.
- Other visible files, including images, PDFs and canvases, sync as whole files up to 16 MiB each. If two devices change the same attachment differently, the plugin pauses that file and reports it under **Show sync status**. Rename the local version to an unused name to keep both.
- Moves within the same file type retain the file ID. Folder moves follow each tracked descendant. An occupied destination pauses the move. A rename between Markdown and another file type publishes the new file separately.
- While the plugin is running, pending moves and deletes are saved locally, including when the server is offline. On startup it detects missing previously synced files. A rename performed entirely while Obsidian was closed appears as a removal plus a new file.
- If a peer has newer content when a deletion arrives, the changed copy survives. A locally edited file can be published again after a remote delete. Files restored from vault trash can sync again.

## Remaining limits

Dot-prefixed paths (including plugin settings and vault trash) and empty folders stay local. Canvases sync as binary files and require manual resolution for simultaneous edits. Server notifications use authenticated HTTP long polling with a periodic reconnect and a polling fallback. Attachments transfer in one request. Revision history, deletion records and retry receipts still grow over time. Shared cursors, collaborator presence, per-user permissions and end-to-end encryption remain open.

## Run the tests

```bash
python3 -m unittest discover -s tests -v
node tests/plugin.cjs
```

The integration test uses Node 20+, two simulated Obsidian vaults and the real Python HTTP handler over byte streams. It exercises lost replies, edits during recovery and plugin restart. A two-device trial in Obsidian is still needed to measure typing latency and verify editor behavior.
