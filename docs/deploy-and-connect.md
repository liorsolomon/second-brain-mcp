# Deploy to Railway and connect MCP clients

## 1. Google OAuth client
In Google Cloud Console, go to **APIs & Services → Credentials → Create OAuth client ID → Web application**.
- Authorized redirect URI: `https://<your-railway-domain>/auth/callback`
- Scopes used: `openid`, `email`

## 2. Railway
Create a service from this repo. It uses the `Dockerfile` and `railway.toml`. Set these variables:

| Variable | Value |
|---|---|
| `SB_BASE_URL` | `https://<your-railway-domain>` |
| `SB_GOOGLE_CLIENT_ID` / `SB_GOOGLE_CLIENT_SECRET` | from step 1 |
| `SB_JWT_SIGNING_KEY` | `python -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `SB_ALLOWED_EMAILS` | your Google account email (comma-separated for more than one) |
| `SB_S3_BUCKET`, `SB_S3_REGION` | from Terraform |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | from `docs/aws-setup.md` step 2 |

Optional, for persistent logins (see [Keep logins across redeploys](#keep-logins-across-redeploys)):

| Variable | Value |
|---|---|
| `SB_OAUTH_STORAGE_DIR` | the volume mount path, e.g. `/data/oauth` |
| `SB_OAUTH_STORAGE_KEY` | optional; encrypts the OAuth state. Defaults to a key derived from `SB_JWT_SIGNING_KEY` |

Optional, for ChatGPT connector callbacks:

| Variable | Value |
|---|---|
| `SB_EXTRA_REDIRECT_URIS` | Comma-separated OAuth redirect URI patterns. Add only the callback URI or patterns shown for your ChatGPT connector. See [Connect ChatGPT](#connect-chatgpt). |
| `SB_ALLOW_DYNAMIC_CLIENT_REGISTRATION` | Leave unset or `false` initially. Set to `true` only if ChatGPT cannot connect using CIMD and requires DCR. See the registration note below. |

Optional, for activity stats (see [Activity stats](#activity-stats)):

| Variable | Value |
|---|---|
| `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` (a reference to the Railway Postgres service) |
| `SB_STATS_RETENTION_DAYS` | optional; days of history to keep, default `730` |
| `SB_STATS_LOG_QUERIES` | optional; `true` stores search text, default `false` |

Check that the deploy is up: `curl https://<domain>/health` should return `{"status":"ok"}`, and any request to `/mcp` without a login should get a 401.

### Keep logins across redeploys
The OAuth proxy keeps registered clients and tokens on disk. By default that disk is the container's own filesystem, so every redeploy wipes it and each client (Claude Code, Claude.ai) has to go through consent and Google sign-in again. To keep that state, put it on a Railway volume:

1. In the Railway service, **right-click the canvas → Volume**, attach it to `second-brain-mcp`, and set the mount path to `/data`.
2. Set `SB_OAUTH_STORAGE_DIR=/data/oauth`.
3. Redeploy and sign in once from each client.

Railway mounts volumes owned by root. The image's entrypoint starts as root only to create `SB_OAUTH_STORAGE_DIR` and hand it to the unprivileged `brain` user (mode 700), then drops to `brain` with `setpriv --no-new-privs` before starting the server, so the server never runs as root. **Don't set `RAILWAY_RUN_UID`.** If the directory still isn't writable, startup fails with `SB_OAUTH_STORAGE_DIR is not writable` rather than silently falling back.

The state is encrypted at rest with Fernet. The key comes from `SB_OAUTH_STORAGE_KEY` if it's set, otherwise it's derived from `SB_JWT_SIGNING_KEY`. If you change that key, or `SB_JWT_SIGNING_KEY`, the old entries can no longer be read. They're ignored rather than causing errors, and every client signs in once more. Changing `SB_JWT_SIGNING_KEY` also invalidates issued tokens.

Notes:
- A service with a volume can only run one replica, and Railway stops the old deployment before it starts the new one, so expect a few seconds of downtime on each deploy.
- The volume only holds OAuth client registrations and tokens. The vault itself stays in S3.

**Check that it works:** sign in from Claude Code (`/mcp`) and call a tool, such as `health`. Then trigger a redeploy (`railway redeploy`, or push a commit) and wait for `/health` to return ok. Call the tool again. It should work without a browser window opening. In the deploy logs, look for `OAuth state persisted under /data/oauth` at startup.

### Activity stats
The `activity` tool shows what has occupied your time (topics, notes, people, projects) from the tool calls clients make. It needs a Postgres database; without one the server logs a warning and runs without it.

1. Add a database to the project: `railway add --database postgres` (or **+ New → Database → PostgreSQL** in the dashboard).
2. In the `second-brain-mcp` service, add the variable `DATABASE_URL` with the value `${{Postgres.DATABASE_URL}}`. That reference resolves to the private-network address (`postgres.railway.internal`), so traffic never leaves Railway's network. Don't enable a public TCP proxy on the database.
3. Redeploy. The deploy logs should show `Activity stats on: recording to Postgres`. The table is created at startup.

To turn stats off, set `SB_STATS=off`. What gets stored, and what never does, is in [SECURITY.md](../SECURITY.md#activity-stats).

### Search index
With the same database, `search` and `context` use a ranked full-text index. There's nothing else to set up. At startup the logs show `Search: ranked full-text index in Postgres`. The first search after the index is created builds it (`search index: N notes indexed` in the logs) and can take a few seconds. After that, only changed notes are indexed again. The index stores note text, so read [SECURITY.md](../SECURITY.md#search-index) first. `SB_SEARCH_INDEX=off` turns it off.

## 3. Connect Claude
- **Claude.ai** (web, desktop, mobile): Settings → Connectors → **Add custom connector** → URL `https://<domain>/mcp`. Sign in with your allowlisted Google account.
- **Claude Code** (any computer):
  ```bash
  claude mcp add --transport http --scope user second-brain https://<domain>/mcp
  ```
  Then run `/mcp` in Claude Code to sign in.

## 4. Connect ChatGPT

1. In ChatGPT web settings, enable Developer mode if it is available for your plan/workspace. Add a custom connector named **Second Brain**, using `https://<your-railway-domain>/mcp` and OAuth authentication.
2. In the connector setup flow, note the exact redirect URI ChatGPT displays. OpenAI currently uses either a callback-ID URI such as `https://chatgpt.com/connector/oauth/<callback_id>` or the stable URI `https://chatgpt.com/connector_platform_oauth_redirect`, depending on the authorization server's metadata and callback mode. Allow the URI shown for your connector.
3. In Railway, set `SB_EXTRA_REDIRECT_URIS` to that URI. For a callback-ID URI, use the supported wildcard form `https://chatgpt.com/connector/oauth/*`; for the stable callback, use the exact URI `https://chatgpt.com/connector_platform_oauth_redirect`. If ChatGPT shows another callback, use its exact value. Redeploy after changing the variable.
4. Complete Google sign-in with an address included in `SB_ALLOWED_EMAILS`.
5. In a chat, enable the **Second Brain** connector and call `health` to verify the connection. For example: “Call health on Second Brain.” ChatGPT may ask for approval before invoking tools that write to the vault.

ChatGPT supports Client ID Metadata Documents (CIMD), which this server leaves available while dynamic client registration is disabled. Try connecting with that default first. If ChatGPT reports that the authorization server requires dynamic client registration, set `SB_ALLOW_DYNAMIC_CLIENT_REGISTRATION=true` and redeploy. This exposes the registration endpoint to unauthenticated clients, who can create OAuth client records even though they still cannot access the vault without an allowlisted Google login. Keep the Google email allowlist enabled and turn DCR off again if it is not needed.

To encourage use of the context tool, you can add a ChatGPT custom instruction such as: “At the start of a conversation about a topic relevant to my Second Brain, call the Second Brain `context` tool with that topic before answering. Log new topics, decisions, and people when relevant.” ChatGPT may not call tools automatically, so invoke `context` directly when needed.

## 5. Obsidian on your laptops and phone
Sync Obsidian with the same bucket using the **Remotely Save** plugin and the dedicated `second-brain-obsidian` IAM user. See [obsidian-sync.md](obsidian-sync.md).

## Running locally (stdio)
```bash
SB_VAULT_PATH=~/path/to/vault uv run second-brain-mcp
claude mcp add second-brain -- uv --directory /path/to/second-brain-mcp run second-brain-mcp
```
