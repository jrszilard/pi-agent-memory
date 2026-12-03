import { Type } from 'typebox';
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent';
import {
  formatSearchText,
  formatSessionWindowText,
  formatSqlText,
  memorySchema,
  memorySearch,
  memorySessionWindow,
  memorySql,
  memoryStatus,
  syncMemory,
} from './memory-helper.mjs';

const SCHEMA_HINT =
  'Tables: print_evidence (+ print_evidence_fts), parts, docs_sections (+ docs_sections_fts), doc_links, sends, session_events (+ session_events_fts). ' +
  'Run `memory_query` with SELECT/WITH only, or `/memory schema` for full column DDL.';

function ensureTrusted(ctx: ExtensionContext): string | null {
  const trusted = typeof (ctx as any).isProjectTrusted === 'function' ? (ctx as any).isProjectTrusted() : true;
  if (!trusted) return 'Agent memory tools are disabled in untrusted workspaces.';
  return null;
}

export default function agentMemoryExtension(pi: ExtensionAPI) {
  pi.registerTool({
    name: 'memory_search',
    label: 'Agent Memory Search (Read-Only FTS5)',
    description:
      'Search the derived SQLite+FTS5 L1 memory index across Markdown notes/decisions/playbooks (`docs_sections`), ' +
      'structured hardware/3D-printing bench evidence (`print_evidence`: QA reports, specs, measurements, photos), ' +
      'and stripped past Pi sessions (`session_events`). Auto-syncs modified files incrementally before querying. ' +
      'Excludes superseded, archived, and retired-hardware records by default unless `include_historical: true`. ' +
      'Use this BEFORE grepping large session or note directories.',
    promptSnippet: 'Search Markdown notes, structured bench/hardware evidence, and past Pi sessions via SQLite FTS5 (read-only)',
    parameters: Type.Object({
      query: Type.String({ description: 'Search terms (e.g. "PETG snap clearance", "OAuth refresh token", "warping anchor")' }),
      scope: Type.Optional(Type.Union([
        Type.Literal('all'),
        Type.Literal('evidence'),
        Type.Literal('docs'),
        Type.Literal('sessions'),
      ], { description: 'Which layer to search: all (default), evidence, docs, or sessions' })),
      project: Type.Optional(Type.String({ description: 'Optional project filter (e.g. "my-app", "hardware-parts", "shared")' })),
      material: Type.Optional(Type.String({ description: 'Optional filament material filter for print_evidence (e.g. "PETG", "PLA", "ASA", "TPU")' })),
      printer: Type.Optional(Type.String({ description: 'Optional printer slug filter (e.g. "core-one", "mk4", "bambu")' })),
      part: Type.Optional(Type.String({ description: 'Optional part_id substring filter (e.g. "cable-clip", "enclosure-lid")' })),
      note_type: Type.Optional(Type.String({ description: 'Optional note_type filter: decision | session | wiki | pattern | stack-ref | debugging | readme' })),
      role: Type.Optional(Type.String({ description: 'Optional session event role filter: user | assistant | compaction | model_change | subagent' })),
      include_historical: Type.Optional(Type.Boolean({ description: 'Include superseded decisions, archive logs, and retired hardware records (default false)' })),
      limit: Type.Optional(Type.Number({ description: 'Max hits per table (default 8, max 200)' })),
    }),
    async execute(_id, params, _signal, _update, ctx) {
      const denied = ensureTrusted(ctx);
      if (denied) return { content: [{ type: 'text', text: denied }], isError: true };
      const res = memorySearch(params, { cwd: ctx.cwd });
      if (!res.ok) {
        return { content: [{ type: 'text', text: `memory_search failed: ${res.error}` }], isError: true };
      }
      return {
        content: [{ type: 'text', text: formatSearchText(res.data) }],
        details: res.data,
      };
    },
  });

  pi.registerTool({
    name: 'memory_query',
    label: 'Agent Memory SQL Query (Read-Only)',
    description:
      'Run a read-only SQLite SELECT/WITH query over the derived L1/L2 memory index. ' +
      'Tables: `print_evidence` (date, part_id, material, printer, nozzle, layer_h_mm, feature, nominal_mm, measured_mm, reading, objective, verbatim_text, next_change, is_historical, source_path), ' +
      '`parts`, `docs_sections` (project, note_type, date, status, hardware_scope, tags, title, heading, body, source_path, start_line), `doc_links`, `sends`, `session_events` (session_id, project, date, seq, role, model, text, tool_summary), ' +
      'plus FTS5 tables `print_evidence_fts`, `docs_sections_fts`, `session_events_fts`. Strictly read-only.',
    promptSnippet: 'Run a read-only SQLite SELECT query over docs_sections, print_evidence, sends, and session_events',
    parameters: Type.Object({
      sql: Type.String({ description: 'Single read-only SQL SELECT or WITH query' }),
      limit: Type.Optional(Type.Number({ description: 'Max rows to return (default 50, max 200)' })),
    }),
    async execute(_id, params, _signal, _update, ctx) {
      const denied = ensureTrusted(ctx);
      if (denied) return { content: [{ type: 'text', text: denied }], isError: true };
      const res = memorySql(params.sql, { cwd: ctx.cwd, limit: params.limit ?? 50 });
      if (!res.ok) {
        return {
          content: [{ type: 'text', text: `SQL error: ${res.error}\n${SCHEMA_HINT}` }],
          isError: true,
        };
      }
      return {
        content: [{ type: 'text', text: formatSqlText(res.data) }],
        details: res.data,
      };
    },
  });

  pi.registerTool({
    name: 'memory_read_session',
    label: 'Read Past Pi Session Window (Read-Only)',
    description:
      'Read a verbatim range of stripped turns (from_seq..to_seq) from a past Pi session found via `memory_search` or `memory_query`. ' +
      'Recovers exact user words, design rationale, and decisions even when a session note omitted them.',
    promptSnippet: 'Read verbatim turns (from_seq..to_seq) from an indexed past Pi session',
    parameters: Type.Object({
      session_id: Type.String({ description: 'Session ID or unique substring from session_events' }),
      from_seq: Type.Number({ description: 'Starting sequence number (inclusive)' }),
      to_seq: Type.Number({ description: 'Ending sequence number (inclusive)' }),
    }),
    async execute(_id, params, _signal, _update, ctx) {
      const denied = ensureTrusted(ctx);
      if (denied) return { content: [{ type: 'text', text: denied }], isError: true };
      const res = memorySessionWindow(params.session_id, params.from_seq, params.to_seq, { cwd: ctx.cwd });
      if (!res.ok) {
        return { content: [{ type: 'text', text: `memory_read_session failed: ${res.error}` }], isError: true };
      }
      return {
        content: [{ type: 'text', text: formatSessionWindowText(res.data) }],
        details: res.data,
      };
    },
  });

  pi.registerCommand('memory', {
    description: 'Inspect or query the local SQLite+FTS5 agent memory index: status | sync | rebuild | schema | search <q> | sql <SELECT>',
    async handler(args, ctx) {
      const denied = ensureTrusted(ctx);
      if (denied) { ctx.ui.notify(denied, 'warning'); return; }
      const raw = (args || '').trim();
      const [sub] = raw.split(/\s+/);
      const tail = raw.slice(sub.length).trim();
      const cmd = (sub || 'status').toLowerCase();

      if (cmd === 'status') {
        const r = memoryStatus({ cwd: ctx.cwd });
        if (!r.ok) { ctx.ui.notify(`memory status error: ${r.error}`, 'error'); return; }
        const c = r.data.counts;
        const s = r.data.sync;
        ctx.ui.notify(
          `Agent Memory DB: ${r.data.db_path} (${r.data.db_mb} MB)\n` +
          `  rows: parts=${c.parts} · print_evidence=${c.print_evidence} · docs_sections=${c.docs_sections} · doc_links=${c.doc_links} · sends=${c.sends} · session_events=${c.session_events}\n` +
          (s ? `  sync: ${s.elapsed_ms} ms (updated=${s.updated_files}, appended_sessions=${s.appended_sessions}, unchanged=${s.unchanged_files}, pruned=${s.pruned_files})` : ''),
          'info',
        );
        return;
      }
      if (cmd === 'sync' || cmd === 'rebuild') {
        const r = syncMemory({ cwd: ctx.cwd }, { full: cmd === 'rebuild' });
        if (!r.ok) { ctx.ui.notify(`memory ${cmd} error: ${r.error}`, 'error'); return; }
        ctx.ui.notify(
          `memory ${cmd}: ${r.data.db_mb} MB in ${r.data.elapsed_ms} ms (updated=${r.data.updated_files}, appended=${r.data.appended_sessions}, unchanged=${r.data.unchanged_files}, errors=${r.data.parse_errors})`,
          'info',
        );
        return;
      }
      if (cmd === 'schema') {
        const r = memorySchema({ cwd: ctx.cwd });
        if (!r.ok) { ctx.ui.notify(`memory schema error: ${r.error}`, 'error'); return; }
        const summary = Object.entries(r.data.tables)
          .map(([t, info]: [string, any]) => `${t} (${info.rows} rows)`)
          .join(', ');
        ctx.ui.notify(`DB: ${r.data.db_path}\nTables: ${summary}`, 'info');
        return;
      }
      if (cmd === 'search') {
        if (!tail) { ctx.ui.notify('Usage: /memory search <query>', 'warning'); return; }
        const r = memorySearch({ query: tail, limit: 6 }, { cwd: ctx.cwd });
        ctx.ui.notify(r.ok ? formatSearchText(r.data) : `search error: ${r.error}`, r.ok ? 'info' : 'error');
        return;
      }
      if (cmd === 'sql') {
        if (!tail) { ctx.ui.notify('Usage: /memory sql <SELECT ...>', 'warning'); return; }
        const r = memorySql(tail, { cwd: ctx.cwd, limit: 25 });
        ctx.ui.notify(r.ok ? formatSqlText(r.data) : `sql error: ${r.error}`, r.ok ? 'info' : 'error');
        return;
      }
      ctx.ui.notify('Usage: /memory status | sync | rebuild | schema | search <query> | sql <SELECT ...>', 'info');
    },
  });
}
