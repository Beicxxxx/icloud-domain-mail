# Changelog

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
