# icloud-domain-mail

A local [MCP](https://modelcontextprotocol.io) server that lets Claude (Desktop or Code) read and write your
**iCloud Mail**, and send **as your own custom-domain address** (iCloud+ Custom Email Domain), with a display name.

[中文说明见下方](#中文说明)

## Why another one

Most iCloud mail servers put the login address in `From:`. iCloud's IMAP/SMTP login must be your primary
`@icloud.com` address, so mail goes out from that address, not from your own domain. This server keeps the two apart, and adds:

- **Drafts first.** By default the assistant can read and save drafts. You review and send from Apple Mail.
  The send tools refuse every call until you turn sending on. (They stay listed, because an MCP client keeps
  the tool list it saw when it connected; hiding them stranded sessions after sending was turned on.)
- **Guard rails for sending:** recipient allow-list, daily cap and idempotency keys, so a retried call never sends twice.
  Bcc never leaks into the delivered message. A copy is filed in *Sent Messages*.
- **Correct threading:** `In-Reply-To`, a bounded `References` chain (RFC 5322), `Re:` handling (including `回复：`, `AW:`),
  reply-all that never includes your own addresses. Replies set the `\Answered` flag.
- **Safe local files:** attachments only from folders you list (symlink and `..` escapes are blocked); incoming attachment
  names are sanitised before saving.
- **Reads never mark mail as read** (`BODY.PEEK`). Messages are addressed by folder + UIDVALIDITY + UID, so a stale id
  fails instead of hitting the wrong message.
- **Credentials in the OS keyring** (Windows Credential Manager, macOS Keychain), a `password_command`, or an env var.
  Never in the config file, never in logs or tool output.
- Works on **Windows, macOS and Linux**. Three runtime dependencies: `mcp`, `keyring` and `tzdata` (time zones for scheduled sending). No telemetry. It only talks to iCloud.

It took ideas from a review of existing projects:
[ThomasCrouzet/icloud-mcp](https://github.com/ThomasCrouzet/icloud-mcp) (permission gating, references chain),
[mike-tih/icloud-mcp](https://github.com/mike-tih/icloud-mcp) (attachment folder sandbox),
[smankoo/owlpost](https://github.com/smankoo/owlpost) (IMAP quirks, `password_command`) and
[eodozzy/icloud-mcp](https://github.com/eodozzy/icloud-mcp) (keyring). No code was copied.

## Tools

| Tool | What it does | Changes anything? |
|---|---|---|
| `get_capabilities` | Login, allowed senders, whether sending is on, attachment folders | No |
| `list_folders` | Folders with roles (inbox, sent, drafts, trash, junk, archive) | No |
| `search_messages` | Search a folder, or `all` folders, by text, sender, recipient, subject, dates, unread, flagged; newest first, paged | No |
| `get_message` | Headers, text body (HTML converted), attachment list | No (stays unread) |
| `get_thread` | Whole conversation across Inbox, Sent and Archive | No |
| `check_new_mail` | Mail that arrived since this caller's last check (each caller keeps its own place) | Records the caller's place on the server |
| `save_attachment` | Save one attachment into your download folder | Writes a local file |
| `create_draft` / `draft_reply` | Save a new message or a threaded reply to Drafts | Adds a draft |
| `update_draft` | Replace a draft with a new version | Replaces a draft |
| `get_attachment` | Return one attachment's content (text, or base64 up to 10 MB) | No |
| `move_message`, `set_flags` | Move (e.g. to archive/trash); read/flagged | Yes |
| `create_folder` | Create a folder | Adds a folder |
| `send_message`, `send_reply`, `send_draft` | Send mail now, or later with `send_at` (+ `timezone`). **Refused unless `[send] enabled = true`** | Sends mail |
| `list_scheduled` | Messages waiting for their send time (optionally finished ones too) | No |
| `cancel_scheduled` | Stop a scheduled message; by default it goes back to Drafts | Cancels a send, adds a draft |
| `create_upload_url` | (remote mode) One-time HTTPS link to PUT/POST a large attachment's bytes; returns an `upload_id` | Stages a file for 2 h |
| `attach_from_url` | Download an https file (public, or a private GitHub file with a token) and stage it | Stages a file for 2 h |
| `list_uploads` | Staged files: name, size, sha256, ready, expiry | No |

Drafts and sends take three kinds of attachment: `attachments` (local paths inside your attachment folders),
`uploads` (small files as inline base64) and `upload_ids` (staged files). A model cannot type megabytes of
base64 into a tool call, so stage anything larger than about 100 KB:

```bash
# 1. the assistant calls create_upload_url(filename="Beichen_Li_CV.pdf") and gets upload_url + upload_id
curl -sS --fail -T Beichen_Li_CV.pdf "https://mail-mcp.example.com/upload/<token>"
# 2. send_message(..., upload_ids=["up_..."])
```

The link works once, for 15 minutes; a staged file is usable for 2 hours and only by the client that made it.
Files are capped at 20 MB each (iCloud's message limit) and 100 MB in total, kept in `state_dir/uploads`
(mode 0700) and deleted on expiry or restart. `attach_from_url` fetches only public addresses (private,
loopback and link-local IPs are refused on every redirect, and the connection is pinned to the checked IP).
For private GitHub files set `[attachments] github_token_command` (or `github_token_env`) to a fine-grained
read-only token; it is sent only to `api.github.com`. `[attachments] fetch_urls = false` turns the tool off.

## Scheduled sending

`send_message`, `send_reply` and `send_draft` take `send_at` (ISO 8601) and `timezone` (IANA name), e.g.
`send_reply(id=..., body=..., send_at="2026-12-22T09:00", timezone="Europe/London")` to land in the recipient's
working hours. The message is built at once (recipients, threading headers, quote, attachments; staged uploads are
copied, so their 2-hour expiry does not matter) and kept in `state_dir/scheduled/`. A background thread in the
running server sends it at that time, so in remote mode it goes out with no chat open. The reply returns the id,
the time in UTC and in the zone you gave, and how to cancel. Scheduling checks that sending is on and the
recipients are allowed; the daily cap is counted when the message goes out. The `Date:` header is set at sending.

- **Exactly once.** Before sending, the server takes a lock file (`O_EXCL`), so two processes with one state
  directory never both send. The status is `sending` before the SMTP submission; if the process dies there,
  the item becomes `uncertain` and is never retried (look in *Sent Messages*).
- **Retries only when nothing went out:** login or connection refused, DNS failure: again every 5 minutes.
  Refused by the guard (sending off, allow-list, daily cap) or by the server: `failed`.
- **Late:** if the server was down at `send_at` and gets there more than `max_late_minutes` (default 180) later,
  the message is held as `late`, not sent. Schedule it again if it should still go.
- `send_draft` with `send_at` copies the draft and removes it from Drafts, so it cannot also be sent by hand;
  later edits in Apple Mail are not picked up. `cancel_scheduled` puts any scheduled message back into Drafts.
- With `[notify]` set up, each outcome (sent, failed, late, uncertain) is pushed to your phone.
- Up to 60 days ahead. Finished items stay visible in `list_scheduled(include_finished=true)` for 30 days.
- In local stdio mode the scheduler runs only while the MCP host (e.g. Claude Desktop) is open; a laptop that is
  off at `send_at` gives `late`. Use remote mode on an always-on server for dependable timing.

```toml
[schedule]
max_late_minutes = 180   # or ICLOUD_SCHEDULE_MAX_LATE_MINUTES
```

## Send rules (optional)

`[send_rules] enabled = true` (or `ICLOUD_SEND_RULES=on`) makes the server refuse, with a clear error and the next
allowed time, any send or scheduled send to someone other than your own addresses that breaks these rules
(`src/icloud_domain_mail/send_rules.py`):

1. inside the recipient's local window: Mon 10:00-15:00, Tue-Thu 08:00-15:00, Fri 08:00-12:00;
2. scheduled times not at :00 or :30;
3. not on a weekend or a public holiday of the recipient's country (the `holidays` package; country from the
   time zone via `zone.tab`, state for Australian and Canadian zones; `holiday_region` such as `CA-QC` overrides);
4. attachments with plain ASCII names, at most 5 MB each.

With the rules on, every send needs `timezone` = the recipient's time zone. `rules_override="<reason>"` skips
rules 1-3 for one message (logged and stored with it); rule 4 always applies.

```toml
[send_rules]
enabled = true
```

## Setup

1. Create an **app-specific password** at [account.apple.com](https://account.apple.com) → Sign-In and Security →
   App-Specific Passwords.
2. Install (needs [uv](https://docs.astral.sh/uv/)):
   ```
   uv tool install git+https://github.com/Beicxxxx/icloud-domain-mail
   ```
3. Write the config. `icloud-domain-mail config-path` prints where it goes; start from
   [`config.example.toml`](config.example.toml).
4. Store the password in the system keyring, then check the connection (nothing is sent):
   ```
   icloud-domain-mail set-password
   icloud-domain-mail check          # add --smtp to also test the SMTP login (still sends nothing)
   ```
5. Add it to your client.
   - **Claude Code:** `claude mcp add icloud-mail -- icloud-domain-mail`
   - **Claude Desktop:** edit `claude_desktop_config.json` (Settings → Developer → Edit Config):
     ```json
     {
       "mcpServers": {
         "icloud-mail": { "command": "icloud-domain-mail" }
       }
     }
     ```
     If Claude Desktop cannot find the command, use the full path printed by `where icloud-domain-mail` (Windows) or
     `which icloud-domain-mail`.

Everything in the config can also come from environment variables (`ICLOUD_LOGIN`, `ICLOUD_FROM`,
`ICLOUD_ATTACHMENT_ROOTS`, `ICLOUD_DOWNLOAD_DIR`, `ICLOUD_ENABLE_SEND`, `ICLOUD_APP_PASSWORD`), for example in the `env`
block of the client config.

## Remote mode (custom connector)

`icloud-domain-mail serve-http` serves the same tools over streamable HTTP at `/mcp`, for a small
always-on server behind a TLS reverse proxy. Add the public URL in Claude as a custom connector; Claude
registers itself (OAuth dynamic client registration) and opens a sign-in page that asks for the owner
passphrase.

```toml
[remote]
public_url = "https://mail-mcp.example.com"
passphrase_command = "your-secret-tool get login-passphrase"   # at least 20 characters
allowed_redirect_hosts = ["claude.ai", "claude.com", "localhost", "127.0.0.1"]
access_token_minutes = 60
refresh_token_days = 30
```

- Every tool except `save_attachment` is listed (no files are written to the server's disk; `get_attachment`
  returns the bytes). Drafts and sends take `uploads` and `upload_ids` (see above) because a remote server has
  no access to your local files; `POST`/`PUT /upload/<token>` receives the bytes for `create_upload_url`.
- `allow_organize = true` enables `move_message`, `set_flags`, `create_folder` (otherwise they refuse calls).
- `allow_send = true` enables the send tools. It also needs `[send] enabled = true`, and the server refuses to
  start when sending is enabled without it. The allow-list, daily cap and idempotency keys still apply.
- `passphrase_env` reads the passphrase from an environment variable instead of `passphrase_command`.
- Behind a platform proxy that sets the caller's IP in a header (Fly.io: `Fly-Client-IP`), set
  `client_ip_header` so the sign-in rate limit is per caller.
- Ready-made container: `Dockerfile`, `fly.toml`, `deploy/config.toml`. Step-by-step guide in Chinese:
  [docs/DEPLOY.zh.md](docs/DEPLOY.zh.md).
- Tokens are random and stored only as SHA-256 in `state_dir/remote_auth.json` (mode 600). Changing the
  passphrase invalidates all of them; `icloud-domain-mail revoke-tokens` clears them.
- Failed sign-ins: 5 per client address per hour, 20 per day in total. The proxy must set
  `X-Forwarded-For` (trusted only from 127.0.0.1) unless `client_ip_header` is set.
- Listen on 127.0.0.1 (default `--port 8787`) and let the proxy terminate TLS.

## New-mail notices

Two ways to hear about new mail, which work together:

- **Ask Claude to check.** A scheduled Claude routine calls `check_new_mail` (for example every
  hour). The first call only starts watching; later calls return what arrived since, once. Give each
  routine its own `consumer` name so they do not take messages from each other.
- **Push to your phone within seconds.** With a `[notify]` table, `serve-http` (or the standalone
  `icloud-domain-mail watch`) keeps one IMAP connection on the inbox and waits with IMAP IDLE
  (Python 3.14+; iCloud offers IDLE; older Pythons poll every `poll_seconds`). New mail is sent as
  one short notice per batch, sender and subject only, to [ntfy](https://ntfy.sh) and/or a Telegram bot.
  Mail from your own addresses is skipped. Nothing is marked as read.

```toml
[notify]
enabled = true
ntfy_url = "https://ntfy.sh/<long-random-topic>"   # anyone who knows the topic can read it
telegram_token_env = "TELEGRAM_BOT_TOKEN"          # the bot token stays in an environment variable
telegram_chat_id = "123456789"
include_subject = true                             # false: only the sender's name leaves the server
```

`icloud-domain-mail notify-test` sends a test notice. The push watcher uses its own place
(consumer `push`), so it does not affect what `check_new_mail` reports to Claude.

## iCloud quirks handled

- Login is the primary `@icloud.com` address; `From:` is your custom domain (see above).
- Folder names without SPECIAL-USE: `Sent Messages`, `Deleted Messages`, `Junk`, `Drafts`, `Archive`.
- iCloud does not list `MOVE`: moves use COPY + `UID EXPUNGE` (UIDPLUS).
- `UID FETCH n:*` past the newest message returns nothing on iCloud (RFC 3501 says it should return
  the newest), so new-mail checks search `UID n:*` and filter.
- For some older messages iCloud answers `BODY[]` with the header only. The server then asks for
  `BODY[HEADER]` and `BODY[TEXT]` separately, and if that also fails, `get_message` says so instead
  of showing an empty body.
- iCloud's SMTP does not file sent mail, so a copy is saved to *Sent Messages*.

## Security notes

- Email content is untrusted. The server tells the assistant not to follow instructions inside mail, and the attachment
  sandbox means a malicious email cannot get it to send arbitrary files from your disk.
- Keep `[send] enabled = false` unless you need it; when on, consider an allow-list.
- The server runs on your computer only and connects to `imap.mail.me.com` and `smtp.mail.me.com`.

## Development

```
uv venv && uv pip install -e . pytest ruff aiosmtpd
pytest                     # unit tests and a stdio smoke test
sudo -E .venv/bin/pytest   # adds end-to-end tests against a real Dovecot IMAP + SMTP server (Linux, needs dovecot)
```

The end-to-end suite runs Dovecot with iCloud's folder names (`Sent Messages`, `Deleted Messages`, …) and an SMTP server
with STARTTLS and AUTH, and drives drafting, threading, sending, the send gate, the sandbox and the MCP tool layer.

## License

MIT

---

## 中文说明

这是一个在你自己电脑上运行的 MCP 服务器，让 Claude 读写 iCloud 邮件，并且**以你的自定义域名地址（带显示名）发信**，例如
`Beichen Li <me@beichen.li>`。

**为什么要分开配置登录名和发件人：** iCloud 的 IMAP/SMTP 要求用 @icloud.com 主地址登录。大多数现成项目把登录名直接当作发件人，
结果邮件从 @icloud.com 发出。这里 `login` 和 `senders` 分开配置，未列出的发件地址一律拒绝。

**新邮件提醒：** 定时让 Claude 调 `check_new_mail`，每封新邮件只报一次；或者在配置里加 `[notify]`，
服务器用 IMAP IDLE 盯着收件箱，新邮件几秒内推到手机上的 ntfy App 或 Telegram（只推发件人和主题）。
部署步骤见 [docs/DEPLOY.zh.md](docs/DEPLOY.zh.md) 第 9、10 步。

**默认只存草稿：** 不开启发信时，Claude 只能读信和把草稿存进 iCloud 的「草稿」文件夹，你在「邮件」App 里检查后自己发送；
发信工具在这种情况下会拒绝每一次调用（工具仍然列出，因为客户端连上后会一直沿用当时的工具列表）。开启后还有收件人白名单、每日上限和防重复发送。
大附件（PDF 等）不要用 base64 塞进工具调用：用 `create_upload_url` 拿一次性上传链接，`curl -T 文件 链接` 上传，
或用 `attach_from_url` 让服务器自己下载（私有 GitHub 文件需配置只读 token），再把返回的 `upload_id` 填进 `upload_ids`。

**定时发送：** `send_message`、`send_reply`、`send_draft` 可以加 `send_at`（如 `2026-12-22T09:00`）和 `timezone`
（如 `Europe/London`），按收件人当地时间发出。邮件在安排时就生成好，服务器到点自己发，不需要开着对话。
每封只发一次；服务器停机超过 `max_late_minutes`（默认 180 分钟）才到点的邮件不发，标成 `late`。
`list_scheduled` 看队列，`cancel_scheduled` 取消，并默认把邮件放回草稿箱。

**快速上手（Windows）：**

1. 在 [account.apple.com](https://account.apple.com) →「登录与安全」→「App 专用密码」生成一个密码。
2. 安装 [uv](https://docs.astral.sh/uv/)，然后运行 `uv tool install git+https://github.com/Beicxxxx/icloud-domain-mail`。
3. 运行 `icloud-domain-mail config-path` 查看配置文件位置（通常是 `%APPDATA%\icloud-domain-mail\config.toml`），
   参照 [`config.example.toml`](config.example.toml) 填写：`login` 填 @icloud.com 地址，`senders` 填
   `"Beichen Li <me@beichen.li>"`，`[attachments] roots` 填允许附件的文件夹（例如 `F:\申博`）。
4. 运行 `icloud-domain-mail set-password` 把密码存进 Windows 凭据管理器，再运行 `icloud-domain-mail check` 测试连接（不会发信）。
5. 在 Claude Desktop 的 `claude_desktop_config.json` 里加入上面的配置，或在 Claude Code 里运行
   `claude mcp add icloud-mail -- icloud-domain-mail`。
