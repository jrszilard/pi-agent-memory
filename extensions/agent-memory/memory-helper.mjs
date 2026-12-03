// Thin Node helper bridging Pi tools/commands to the deterministic Python SQLite+FTS5 engine.
import { execFileSync } from 'node:child_process';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

const HERE = dirname(fileURLToPath(import.meta.url));
export const ENGINE_PATH = join(HERE, 'memory_engine.py');

function runEngine(args, { cwd = process.cwd(), dbPath, configPath, noSync = false, timeout = 30000 } = {}) {
  const fullArgs = [ENGINE_PATH, '--cwd', cwd];
  if (configPath) fullArgs.push('--config', configPath);
  if (dbPath) fullArgs.push('--db', dbPath);
  if (noSync) fullArgs.push('--no-sync');
  fullArgs.push(...args);

  try {
    const stdout = execFileSync('python3', fullArgs, {
      encoding: 'utf8',
      timeout,
      maxBuffer: 8 * 1024 * 1024,
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    return { ok: true, data: JSON.parse(stdout) };
  } catch (err) {
    const stderr = String(err?.stderr || '').trim();
    let msg = stderr || String(err?.message || err);
    try {
      const parsed = JSON.parse(stderr);
      if (parsed?.error) msg = parsed.error;
    } catch { /* raw stderr */ }
    return { ok: false, error: msg };
  }
}

export function syncMemory(opts = {}, { full = false } = {}) {
  return runEngine(full ? ['sync', '--full'] : ['sync'], { ...opts, timeout: full ? 120000 : 45000 });
}

export function memoryStatus(opts = {}) {
  return runEngine(['status'], opts);
}

export function memorySchema(opts = {}) {
  return runEngine(['schema'], opts);
}

export function memorySearch(params = {}, opts = {}) {
  const args = ['search', String(params.query ?? '')];
  if (params.scope) args.push('--scope', String(params.scope));
  if (params.project) args.push('--project', String(params.project));
  if (params.material) args.push('--material', String(params.material));
  if (params.printer) args.push('--printer', String(params.printer));
  if (params.part) args.push('--part', String(params.part));
  if (params.note_type) args.push('--note-type', String(params.note_type));
  if (params.role) args.push('--role', String(params.role));
  if (params.include_historical) args.push('--include-historical');
  if (params.limit != null) args.push('--limit', String(params.limit));
  return runEngine(args, opts);
}

export function memorySql(statement, { limit = 50, ...opts } = {}) {
  return runEngine(['sql', String(statement ?? ''), '--limit', String(limit)], opts);
}

export function memorySessionWindow(sessionId, fromSeq, toSeq, opts = {}) {
  return runEngine(
    ['session-window', String(sessionId), '--from-seq', String(fromSeq), '--to-seq', String(toSeq)],
    opts,
  );
}

export function formatSearchText(data) {
  const lines = [];
  const ev = data?.evidence ?? [];
  const docs = data?.docs ?? [];
  const sess = data?.sessions ?? [];

  if (ev.length) {
    lines.push(`### print_evidence (${ev.length})`);
    for (const r of ev) {
      const meta = [r.date, r.part_id, r.iteration_id, r.material, r.printer, r.nozzle, r.reading ? `reading=${r.reading}` : '']
        .filter(Boolean).join(' · ');
      lines.push(`- [${r.source_kind}] ${meta}`);
      if (r.feature) {
        const dims = (r.nominal_mm != null || r.measured_mm != null) ? ` (nom=${r.nominal_mm} meas=${r.measured_mm})` : '';
        lines.push(`  feature: ${r.feature}${dims}`);
      }
      if (r.snippet) lines.push(`  ${r.snippet}`);
      if (r.next_change) lines.push(`  next: ${r.next_change}`);
      lines.push(`  source: ${r.source_path}:${r.line_no ?? 1}`);
    }
  }
  if (docs.length) {
    lines.push(`### docs_sections (${docs.length})`);
    for (const d of docs) {
      const meta = [d.date, d.project, d.note_type, d.status, d.hardware_scope].filter(Boolean).join(' · ');
      lines.push(`- ${meta} | ${d.title} § ${d.heading}`);
      if (d.snippet) lines.push(`  ${d.snippet}`);
      lines.push(`  source: ${d.source_path}:${d.start_line}-${d.end_line}`);
    }
  }
  if (sess.length) {
    lines.push(`### session_events (${sess.length})`);
    for (const s of sess) {
      const meta = [s.date, s.project, s.role, s.model, `seq=${s.seq}`].filter(Boolean).join(' · ');
      lines.push(`- ${meta} | session=${s.session_id}`);
      if (s.snippet) lines.push(`  ${s.snippet}`);
      if (s.tool_summary) lines.push(`  tools: ${s.tool_summary}`);
    }
  }
  return lines.length ? lines.join('\n') : '(no matches — try broader terms, include_historical=true, or memory_query SQL)';
}

export function formatSqlText(data) {
  const cols = data?.columns ?? [];
  const rows = data?.rows ?? [];
  const hdr = `SQL returned ${data?.row_count ?? rows.length} row(s)${data?.truncated ? ' (truncated)' : ''} · cols=[${cols.join(', ')}]`;
  if (!rows.length) return hdr;
  return [hdr, ...rows.map(r => JSON.stringify(r))].join('\n');
}

export function formatSessionWindowText(data) {
  const turns = data?.turns ?? [];
  if (!turns.length) return `(no turns found for session=${data?.session_id} seq ${data?.from_seq}..${data?.to_seq})`;
  return turns.map(t => {
    const hdr = `[seq=${t.seq} · ${t.date} · ${t.role}${t.model ? ` · ${t.model}` : ''}]`;
    const parts = [hdr];
    if (t.text) parts.push(t.text);
    if (t.tool_summary) parts.push(`tools: ${t.tool_summary}`);
    return parts.join('\n');
  }).join('\n---\n');
}
