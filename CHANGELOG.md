# Changelog

## 0.2.0 (unreleased)

Remote mode (`serve-http`): streamable HTTP behind a single-owner OAuth login, so Claude on the web,
mobile or in cloud sessions can use the mailbox as a custom connector. Read and draft tools only;
refuses to start when sending is enabled. Tokens stored as SHA-256 only; changing the passphrase
revokes all tokens; failed logins rate-limited. `revoke-tokens` command. Every tool call is logged
(name and result, no content).

## 0.1.0 (unreleased)

First version: read, search, threads, drafts, threaded replies, guarded sending, attachment sandbox,
custom-domain sender with display name, keyring credentials.
