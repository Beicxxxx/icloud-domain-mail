# Changelog

## 0.7.0 (unreleased)

Send rules (`[send_rules] enabled = true` or `ICLOUD_SEND_RULES=on`, off by default): sends and scheduled sends to
anyone but your own addresses are refused outside the recipient's local window (Mon 10-15, Tue-Thu 8-15, Fri 8-12),
on weekends and public holidays (`holidays` package, region from the time zone or `holiday_region`), at :00/:30 for
scheduled times, and with non-ASCII or over-5 MB attachments. The error names the next allowed time. Send tools take
`timezone` (required with the rules on), `holiday_region` and `rules_override` (reason; skips the time rules,
logged). New dependency `holidays`.

## 0.6.0 (unreleased)

Scheduled sending: `send_message`, `send_reply` and `send_draft` take `send_at` (ISO 8601) and `timezone` (IANA).
The message is built at once and kept in `state_dir/scheduled/`; a background thread in the running server
(`serve-http` or stdio) sends it at that time. Exactly once across processes (O_EXCL claim file, `sending` status
before submission, `uncertain` after a crash, never retried); retries every 5 minutes only for errors that prove
nothing was submitted; held as `late` past `[schedule] max_late_minutes` (default 180). New tools
`list_scheduled` and `cancel_scheduled` (puts the message back into Drafts). Outcomes go to the `[notify]`
channels. New dependency `tzdata`, for time zones on Windows and slim containers.

## 0.5.0 (unreleased)

Large attachments: `create_upload_url` (remote mode) returns a one-time `/upload/<token>` link for the raw
bytes, and `attach_from_url` downloads an https file on the server (public addresses only; private GitHub
files with an optional read token). Both return an `upload_id` that drafts and sends take in `upload_ids`;
`list_uploads` shows staged files. Staged files belong to the OAuth client that made them, expire after 2 hours,
are capped at 20 MB each and 100 MB in total. Send and organise tools are now always listed and refuse calls
while switched off: an MCP client keeps the tool list it first saw, so hiding them left sessions without send
tools after sending was turned on.

## 0.4.0 (unreleased)

New mail: `check_new_mail` returns what arrived since a caller's last check, once, with a separate
place per caller and no read flags touched. Optional `[notify]` push: IMAP IDLE (Python 3.14+) or
polling, one short notice per batch to ntfy and/or Telegram, own mail skipped; runs inside
`serve-http` or as `icloud-domain-mail watch`; `notify-test` command. `search_messages` takes
`folder="all"`. iCloud fixes: new-mail checks do not rely on `UID FETCH n:*`; when iCloud returns
only the header for an older message, the body is fetched again as HEADER + TEXT, and
`get_message` warns if it is still missing. Container image moves to Python 3.14 for IDLE.

## 0.3.0 (unreleased)

Remote mode can offer the full mailbox: `allow_organize` (move, flags, `create_folder`) and `allow_send`
(send tools; also needs `[send] enabled`). New `get_attachment` returns attachment content, and drafts and
sends take `uploads` (base64 files), so nothing depends on the server's disk. `passphrase_env`,
`client_ip_header` and `ICLOUD_REMOTE_*` environment overrides for containers. `check --smtp` tests the
SMTP login without sending. Dockerfile, fly.toml and a Chinese deployment guide.

## 0.2.0 (unreleased)

Remote mode (`serve-http`): streamable HTTP behind a single-owner OAuth login, so Claude on the web,
mobile or in cloud sessions can use the mailbox as a custom connector. Read and draft tools only;
refuses to start when sending is enabled. Tokens stored as SHA-256 only; changing the passphrase
revokes all tokens; failed logins rate-limited. `revoke-tokens` command. Every tool call is logged
(name and result, no content).

## 0.1.0 (unreleased)

First version: read, search, threads, drafts, threaded replies, guarded sending, attachment sandbox,
custom-domain sender with display name, keyring credentials.
