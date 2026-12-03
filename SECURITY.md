# Security and Privacy Model

`pi-agent-memory` is a **100% local, offline, read-only query extension** for Pi.

## Local Data Flow

- **No network or LLM calls:** Indexing and querying run purely locally via Python's standard-library `sqlite3` (with FTS5) and `PyYAML`. Nothing is uploaded or transmitted by this extension.
- **Derived cache only:** The SQLite database (default `~/.pi/agent/cache/agent-memory.db`) is a disposable local index derived from plain-text files on disk. Keep it outside all Git repositories.
- **Session log stripping:** When indexing Pi `.jsonl` session logs, base64 image blobs, model `thinking` blocks, and `toolResult` payloads are skipped. Note that user prompts and assistant text *are* indexed into your local cache DB; do not paste secrets into prompts or notes, and keep `~/.pi/agent/cache/` private (`0700`/`0600`).
- **Workspace trust boundary:** All registered Pi tools (`memory_search`, `memory_query`, `memory_read_session`) and `/memory` commands refuse to execute when Pi reports `ctx.isProjectTrusted() === false`.
- **Read-only SQL sandboxing:** Query operations open the SQLite file with URI `mode=ro`, set `PRAGMA query_only = ON`, forbid multi-statement SQL and non-`SELECT`/`WITH` prefixes, and enforce a `sqlite3` authorizer callback that denies all DDL, DML, `ATTACH`, and mutating `PRAGMA` statements (permitting only `SELECT`, `READ`, `FUNCTION`, `RECURSIVE`, and FTS5's read-only `PRAGMA data_version`).

## Contributor & Release Hygiene

1. `.gitignore` denies files by default (`*`) and allowlists only code, documentation, and synthetic tests. Never force-add `.db` caches, session logs, private notes, credentials, or local machine paths.
2. Run `npm test`, `npm run test:pi`, and `npm run check:release` before committing or pushing.
3. For a committed revision, run `python3 scripts/check-release.py HEAD` to verify the exact Git tree payload contains no secrets, private network addresses, absolute home paths, binary blobs, or unexpected files.

If you discover a security bug, please report it privately to the repository maintainer rather than posting exploit payloads or private data in a public issue.
