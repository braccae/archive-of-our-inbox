# archive-of-our-inbox

A single-container Python / Twisted IMAP/IMAPS server that routes clients to independent virtual mailboxes based on IMAP login username:

| Login Username (case-insensitive) | Alias | Backing Store | Behavior |
|---|---|---|---|
| `feeds@localhost` | `feeds` | SQLite (`mail.sqlite`) | AO3 Atom/RSS poller fetches feeds via FlareSolverr, applies filters, and inserts RFC 5322 messages. |
| `subscriptions@localhost` | `subscriptions` | Maildir + Git (`GIT_REPO/Maildir`) | Persistent Maildir synchronized with a Git remote (`pull` on `SELECT`, debounced commit/push). |
| `ephemeral@localhost` *(opt-in)* | `ephemeral` | Temp Maildir (`/tmp/ephemeral-maildir`) | Optional temporary mailbox wiped on startup for smoke testing (`EPHEMERAL_ENABLED=true`). |

Unrecognized usernames or usernames for disabled backends fail login immediately (`NO` / `UnauthorizedLogin`).

## Architecture

```text
  AO3 Atom Feeds ──▶ FlareSolverr ──▶ Poller Thread ──▶ mail.sqlite
                                                             │
                                               SqliteMailbox ┤
                                                             ▼
                                            archive-of-our-inbox (Twisted IMAPS 127.0.0.1:993)
                                                             ▲
                                             MaildirMailbox  ┤
                                                             │ (pull on SELECT; debounced commit/push)
  External Mail Store (GitHub / bare Git) ◀──── GitSync ◀────┘

                    IMAPS 127.0.0.1:993 (same pod / compose network)
                      ├──▶ Consumer 1 (e.g. AutomatedFanfic, user=feeds@localhost)
                      └──▶ Consumer 2 (e.g. AutomatedFanfic, user=subscriptions@localhost)
```

### Key Design Choices

- **Native IMAPS on port 993:** Downstream FanFicFare tooling connects via `imaplib.IMAP4_SSL` on port `993` without certificate verification and expects a non-empty password. By default, `archive-of-our-inbox` serves IMAPS on `127.0.0.1:993` with an in-memory ephemeral self-signed RSA-2048 certificate (or explicit PEM files / plaintext TCP), and accepts any non-empty password for configured accounts.
- **`IDLE` disabled in `CAPABILITY`:** Clients poll reliably (`imap_idle = false`, `sleep_time = 30`).
- **Python 3.15 + `uv`:** Uses `pyproject.toml` and `uv.lock` for deterministic dependency management, built onto `python:3.15-slim-trixie` in the OCI container.

## Quick Start with `uv`

```bash
uv sync --frozen
uv run archive-of-our-inbox check
uv run archive-of-our-inbox serve --imap-only
```

## CLI Subcommands

Invoke via `archive-of-our-inbox` (or `python -m archive_of_our_inbox`). If no subcommand is supplied, `serve` is assumed.

- `serve [--imap-only] [--no-poller] [--feed <key>] [--verbose]`: Run the unified Twisted IMAPS reactor and enabled background workers.
- `check`: Validate all `*.toml` feed files in `FEEDS_DIR` and exit `1` on any error.
- `status`: Print feeds DB counts, per-feed `last_ok`/`last_error`, SQLite mailbox counts, and subscriptions Maildir counts + `UIDVALIDITY`.
- `health`: Check FlareSolverr reachability (`GET FLARESOLVERR_URL/`), print HTTP status, and exit `0` or `1`.
- `poll-once [--feed <key>] [--backfill <N>] [--dry-run] [--verbose]`: Run a single synchronous poll pass and exit.
- `search-to-feed <search_url> [-o path] [--feed-url url] [--name name]`: Generate a feed TOML template from an AO3 works search URL.

## OCI Container Usage (Podman / Buildah)

Build the OCI container locally:

```bash
podman build --format oci --file Containerfile --tag localhost/archive-of-our-inbox:latest .
```

Run rootless with non-root UID `1000` and `CAP_NET_BIND_SERVICE` so port `993` binds cleanly:

```bash
podman run --rm \
  --userns=keep-id --user 1000:1000 \
  --cap-add=NET_BIND_SERVICE \
  -v ./feeds:/feeds:ro \
  -v ./data:/data:rw \
  localhost/archive-of-our-inbox:latest
```

### Podman Quadlets

Reference unit files are provided in [`deploy/quadlet/`](deploy/quadlet/):

- [`archive-of-our-inbox.pod`](deploy/quadlet/archive-of-our-inbox.pod): Shared pod network (publishes Calibre-Web UI only; keeps port `993` internal to the pod).
- [`archive-of-our-inbox.container`](deploy/quadlet/archive-of-our-inbox.container): Core IMAP/poller service with `AddCapability=CAP_NET_BIND_SERVICE` and `UserNS=keep-id`.
- [`flaresolverr.container`](deploy/quadlet/flaresolverr.container): FlareSolverr sidecar for AO3 feed fetching.
- [`aff-feeds.container`](deploy/quadlet/aff-feeds.container) & [`aff-subscriptions.container`](deploy/quadlet/aff-subscriptions.container): AutomatedFanfic consumers (`feeds@localhost` and `subscriptions@localhost`).
- [`calibre-web.container`](deploy/quadlet/calibre-web.container): Optional Calibre-Web frontend.

Copy the desired `.pod` and `.container` units to `~/.config/containers/systemd/` (adjusting volume paths), then reload systemd:

```bash
systemctl --user daemon-reload
systemctl --user start archive-of-our-inbox-pod.service
```

### Compose Example

A vendor-neutral Compose file is available at [`compose.example.yml`](compose.example.yml) for use with `podman compose`:

```bash
podman compose -f compose.example.yml up -d
```

## Configuration Reference (Environment Variables)

### Server & TLS

| Variable | Default | Description |
|---|---|---|
| `IMAP_HOST` | `127.0.0.1` | Bind address (`0.0.0.0` for bridge networks). |
| `IMAP_PORT` | `993` (TLS) / `1143` (plain) | Explicit value always wins. |
| `IMAP_TLS` | `true` | Set `0`, `false`, or `no` for plaintext TCP. |
| `IMAP_TLS_CERT` | `""` | Optional PEM certificate path (must pair with `IMAP_TLS_KEY`). |
| `IMAP_TLS_KEY` | `""` | Optional PEM private key path (must pair with `IMAP_TLS_CERT`). |
| `IMAP_TLS_CERT_OUT` | `""` | Atomically write generated ephemeral PEM cert (`0644`) here. |
| `EPHEMERAL_ENABLED` | `false` | Enable `ephemeral@localhost` / `ephemeral` login. |
| `EPHEMERAL_MAILDIR` | `/tmp/ephemeral-maildir` | Path for ephemeral Maildir. |
| `WIPE_EPHEMERAL` | `true` | Wipe `EPHEMERAL_MAILDIR` on startup when truthy. |
| `LOG_LEVEL` | `INFO` | Logging verbosity (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`; `--verbose` forces `DEBUG`). |

### Feeds Pipeline (`feeds@localhost`)

| Variable | Default | Description |
|---|---|---|
| `FEEDS_ENABLED` | `true` | Set `false` to disable `feeds@localhost` and poller. |
| `FEEDS_DIR` | `/feeds` | Directory of `*.toml` feed definitions (rescanned each tick). |
| `STATE_DB` | `/data/feeds/state.sqlite` | SQLite feed/work dedupe state DB. |
| `MAIL_DB` | `/data/feeds/mail.sqlite` | SQLite mailbox DB. |
| `STATUS_FILE` | `/data/feeds/status.json` | Atomic poller status JSON snapshot. |
| `FEEDS_TO_ADDR` | `feeds@localhost` | `To:` header on generated emails. |
| `FEEDS_FROM_ADDR` | `Archive of Our Inbox <feeds@localhost>` | `From:` header on generated emails. |
| `FEEDS_RETENTION_DAYS` | `30` | Delete `\Seen` SQLite messages older than N days (`0` disables). |
| `FLARESOLVERR_URL` | `http://127.0.0.1:8191` | FlareSolverr base URL (`POST /v1`). |
| `FLARE_MAX_TIMEOUT_MS` | `60000` | `maxTimeout` passed to FlareSolverr. |
| `MIN_REQUEST_GAP_SECONDS` | `15` | Minimum global gap between outbound FlareSolverr requests. |
| `TICK_SECONDS` | `30` | Poller loop sleep interval (`>= 5`). |
| `RESEND_ON_UPDATE` | `false` | Resend a work if `entry.updated > stored.feed_updated`. |
| `ALLOWED_FEED_HOSTS` | `archiveofourown.org,www.archiveofourown.org` | Comma-separated SSRF allowlist for `[feed].url`. |
| `AO3_COOKIES_FILE` | `""` | Optional JSON cookie list passed to FlareSolverr. |

In feed TOML `[filters]`, `words_min`, `words_max`, and `min_kudos` treat `0`, `-1`, or omitting the key as unlimited/disabled. `[feed]` accepts `poll_interval` (or `poll_interval_seconds`).

AO3 HTML works/search URLs (such as `https://archiveofourown.org/tags/<Tag>/works` or `/works?...`) are recommended because they support `?page=N` backfill pagination, sort recently updated multi-chapter works, and include full stats (`kudos`, `words`, `language`, `complete`, tags, and characters). Legacy Atom URLs (`https://archiveofourown.org/tags/<id>/feed.atom`) are also supported, though AO3 Atom feeds omit kudos/bookmarks/hits and ignore `?page=N` pagination.

### Subscriptions Pipeline (`subscriptions@localhost`)

| Variable | Default | Description |
|---|---|---|
| `SUBSCRIPTIONS_ENABLED` | `true` | Set `false` to disable `subscriptions@localhost` and Git sync. |
| `GIT_REPO` | `/data/subscriptions` | Git working tree root. |
| `GIT_MAILDIR` | `$GIT_REPO/Maildir` | Maildir directory inside the Git repo (`{cur,new,tmp}`). |
| `UIDMAP` | `$GIT_REPO/.uidmap.json` | JSON UID map, excluded via `.git/info/exclude` (never committed). |
| `GIT_REMOTE` | `""` | Git remote URL (empty runs local-only Git repo). |
| `GIT_BRANCH` | `main` | Target branch for init, pull, and push. |
| `GIT_SYNC_DELAY` | `3600` | Debounce window in seconds before committing/pushing mutations. |
| `GIT_RETRY_DELAY` | `60` | Retry delay in seconds after a failed background sync. |
| `GIT_AUTHOR_NAME` | `Archive of Our Inbox` | Author/committer name for sync commits. |
| `GIT_AUTHOR_EMAIL` | `archive-of-our-inbox@localhost` | Author/committer email for sync commits. |
| `SUBSCRIPTIONS_RETENTION_DAYS` | `30` | Delete `\Seen` Maildir files older than N days (`0` disables). |
| `PRUNE_INTERVAL` | `21600` | Maildir retention timer interval in seconds (6 hours). |
| `GIT_SSH_COMMAND` | *(auto)* | Defaults to `/secrets/deploy_key` + `/secrets/known_hosts` if `/secrets/deploy_key` exists. |

## Testing

```bash
uv run python -m unittest discover -s tests -v
```
