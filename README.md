# icloud-domain-mail

A local [MCP](https://modelcontextprotocol.io) server that lets Claude (Desktop or Code) read and write your
**iCloud Mail**, and send **as your own custom-domain address** (iCloud+ Custom Email Domain), with a display name.

[中文说明见下方](#中文说明)

## Why another one

Most iCloud mail servers put the login address in `From:`. iCloud's IMAP/SMTP login must be your primary
`@icloud.com` address, so mail goes out from that address, not from your own domain. This server keeps the two apart, and adds:

- **Drafts first.** By default the assistant can read and save drafts. You review and send from Apple Mail.
  The send tools are not even listed until you turn sending on.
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
- Works on **Windows, macOS and Linux**. Two runtime dependencies: `mcp` and `keyring`. No telemetry. It only talks to iCloud.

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
| `search_messages` | Search a folder by text, sender, recipient, subject, dates, unread, flagged; newest first, paged | No |
| `get_message` | Headers, text body (HTML converted), attachment list | No (stays unread) |
| `get_thread` | Whole conversation across Inbox, Sent and Archive | No |
| `save_attachment` | Save one attachment into your download folder | Writes a local file |
| `create_draft` / `draft_reply` | Save a new message or a threaded reply to Drafts | Adds a draft |
| `update_draft` | Replace a draft with a new version | Replaces a draft |
| `get_attachment` | Return one attachment's content (text, or base64 up to 10 MB) | No |
| `move_message`, `set_flags` | Move (e.g. to archive/trash); read/flagged | Yes |
| `create_folder` | Create a folder | Adds a folder |
| `send_message`, `send_reply`, `send_draft` | Send mail. **Only listed when `[send] enabled = true`** | Sends mail |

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

- Read and draft tools, plus `get_attachment` (returns the bytes; no file on the server). Drafts and sends
  take `uploads` (base64 files) because a remote server has no access to your local files.
- `allow_organize = true` adds `move_message`, `set_flags`, `create_folder`.
- `allow_send = true` adds the send tools. It also needs `[send] enabled = true`, and the server refuses to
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

**默认只存草稿：** 不开启发信时，Claude 只能读信和把草稿存进 iCloud 的「草稿」文件夹，你在「邮件」App 里检查后自己发送；
发信工具在这种情况下根本不会出现在 Claude 的工具列表里。开启后还有收件人白名单、每日上限和防重复发送。

**快速上手（Windows）：**

1. 在 [account.apple.com](https://account.apple.com) →「登录与安全」→「App 专用密码」生成一个密码。
2. 安装 [uv](https://docs.astral.sh/uv/)，然后运行 `uv tool install git+https://github.com/Beicxxxx/icloud-domain-mail`。
3. 运行 `icloud-domain-mail config-path` 查看配置文件位置（通常是 `%APPDATA%\icloud-domain-mail\config.toml`），
   参照 [`config.example.toml`](config.example.toml) 填写：`login` 填 @icloud.com 地址，`senders` 填
   `"Beichen Li <me@beichen.li>"`，`[attachments] roots` 填允许附件的文件夹（例如 `F:\申博`）。
4. 运行 `icloud-domain-mail set-password` 把密码存进 Windows 凭据管理器，再运行 `icloud-domain-mail check` 测试连接（不会发信）。
5. 在 Claude Desktop 的 `claude_desktop_config.json` 里加入上面的配置，或在 Claude Code 里运行
   `claude mcp add icloud-mail -- icloud-domain-mail`。
