# Pi Agent Memory (`pi-agent-memory`)

**A deterministic, zero-LLM L0/L1/L2 SQLite + FTS5 memory extension for [Pi](https://github.com/earendil-works/pi).**

Inspired by Arjun Kumar's [*"The Bitter Lesson for Agent Memory"*](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory) at [Hatchery](https://hatchery.build/). Keep plain-text files in Git (Markdown decisions/notes, structured YAML/CSV/JSONL records, and Pi session logs) as your **lossless L2 source of truth**, and let a fast, disposable local SQLite + FTS5 database serve as your **L1 search index**. No vector database, no background embedding API calls, no proprietary cloud memory store.

## Why L0 / L1 / L2?

Large agent knowledge bases tend to fail in two opposite ways: either session-start index files bloat to tens of thousands of tokens, or aggressive LLM summarization destroys the exact numbers and conditioning variables you need later (material, hardware revision, tolerances, verbatim user intent).

`pi-agent-memory` separates three clean layers:

| Layer | What lives there | Lifecycle |
|---|---|---|
| **L0 — Hot Cache** | Thin per-project `_index.md` files (active locks, active threads, active open questions; keep ≤12 KB) | Loaded at session start |
| **L1 — Derived Index** | Local SQLite + FTS5 database (`~/.pi/agent/cache/agent-memory.db`) | Disposable cache; auto-refreshes incrementally on query (`mtime_ns`/size + JSONL byte-offset append) |
| **L2 — Lossless Truth** | Markdown notes/decisions/playbooks, structured hardware/3D-printing `spec.yaml` + `qa/iterations/*.yaml` + `measurements.csv` + `sent.json`, optional `photos.jsonl`, and Pi `.jsonl` session logs | Plain text on disk / in Git; never rewritten by the indexer |

Compression happens at **query time** (via SQL filters + BM25 snippets + targeted verbatim session windows), not by lossy write-time summarization.

## Tools exposed to Pi

All three tools are **strictly read-only**, available in both Plan and Build modes, and disabled automatically in untrusted workspaces (`ctx.isProjectTrusted()`):

- **`memory_search`** — BM25-ranked FTS5 search across `docs_sections` (Markdown notes/decisions/wiki), `print_evidence` (structured YAML/CSV/photo hardware records), and stripped `session_events` (past Pi conversations). Supports conditioning filters (`scope`, `project`, `material`, `printer`, `part`, `note_type`, `role`) and excludes superseded/retired/archived records by default (`include_historical: false`).
- **`memory_query`** — Strictly read-only SQLite `SELECT` / `WITH` queries over `docs_sections`, `doc_links`, `parts`, `print_evidence`, `sends`, `session_events`, and their FTS5 virtual tables.
- **`memory_read_session`** — Reads a verbatim range of stripped turns (`from_seq..to_seq`) from any indexed past Pi session so an agent can recover exact user words and design rationale even when a session note omitted them.

### Slash command

- `/memory status` — DB path, size, row counts, and last sync timing
- `/memory sync` — incremental refresh
- `/memory rebuild` — clean full rebuild from L2 files
- `/memory schema` — inspect tables, row counts, and DDL
- `/memory search <query>` — quick operator search
- `/memory sql <SELECT ...>` — quick operator read-only SQL

## Requirements

- Node.js `>=22.13.0`
- Python `3.10+` with `PyYAML` (`python3 -c "import yaml"`) and stdlib `sqlite3` (compiled with FTS5)
- Pi coding agent (`@earendil-works/pi-coding-agent`)

## Installation

Clone next to your workspace (or install as a local Pi package) and add its path to `~/.pi/agent/settings.json`:

```json
{
  "packages": [
    "/path/to/pi-agent-memory"
  ]
}
```

Restart Pi to load the extension.

## Discovery & Configuration

Out of the box, `memory_engine.py` walks up from the active workspace (`cwd`) to auto-discover:
- A `knowledge-base/` or `notes/` directory (Markdown files with optional YAML frontmatter)
- Optional structured 3D-printing / hardware repos containing `platform.consumer.yaml` + `parts/` (compatible with [`model-agnostic-3d-printing-workflow`](https://github.com/jrszilard/model-agnostic-3d-printing-workflow))
- Optional `media/photos.jsonl` metadata index
- Pi session logs in `$PI_CODING_AGENT_DIR/sessions/` (defaults to `~/.pi/agent/sessions/`)

To configure explicit paths, disable session indexing, or mark retired hardware/printers as historical by default, create `~/.pi/agent/agent-memory.json` (outside any Git repository):

```json
{
  "db_path": "~/.pi/agent/cache/agent-memory.db",
  "notes_dirs": ["/path/to/your/knowledge-base"],
  "cad_repos": ["/path/to/your/parts-repo"],
  "photos_files": ["/path/to/your/media/photos.jsonl"],
  "sessions_dirs": ["~/.pi/agent/sessions"],
  "retired_printers": ["old-printer-slug"],
  "index_sessions": true
}
```

## Session Log Stripping & Safety

- **Zero bloat:** Pi `.jsonl` logs are parsed incrementally via saved `byte_offset` + `last_seq`. Base64 image payloads, `thinking` blocks, and verbose `toolResult` dumps are deliberately skipped; only user turns, assistant prose, compact tool-call summaries, compactions, and model switches are indexed.
- **Triple read-only SQLite lock:** `memory_query`, `memory_search`, and `memory_read_session` open SQLite with URI `mode=ro`, execute `PRAGMA query_only = ON`, and install a `sqlite3` authorizer callback allowing only `SELECT`, `READ`, `FUNCTION`, `RECURSIVE`, and FTS5's read-only `PRAGMA data_version`.
- **100% local & offline:** No network requests, no external API keys, and no LLM calls. See [`SECURITY.md`](SECURITY.md).

## Running Tests & Release Guard

```bash
# Isolated unit tests (Node + Python SQLite/FTS5 engine)
npm test

# Real Pi extension loader & tool/command integration tests
npm run test:pi

# Public-release hygiene check (allowlisted paths + secret/path/binary scan)
npm run check:release
```

## Credits & Inspiration

The L0/L1/L2 tiered memory design — lossless plain-text source of truth, disposable queryable database index, thin hot-cache summaries, and query-time compression instead of lossy write-time summarization — is directly inspired by **Arjun Kumar** and **Hatchery**:

- [The Bitter Lesson for Agent Memory — Hatchery](https://hatchery.build/blog/the-bitter-lesson-for-agent-memory)

## License

[MIT](LICENSE)
