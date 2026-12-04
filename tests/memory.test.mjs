import assert from 'node:assert/strict';
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import {
  formatSearchText,
  formatSessionWindowText,
  memorySchema,
  memorySearch,
  memorySessionWindow,
  memorySql,
  memoryStatus,
  syncMemory,
} from '../extensions/agent-memory/memory-helper.mjs';

function makeFixture() {
  const root = mkdtempSync(join(tmpdir(), 'agent-memory-unit-'));
  const kb = join(root, 'knowledge-base');
  const cad = join(root, 'projects', 'demo-parts');
  const sessions = join(root, 'sessions', '--tmp-demo-parts--');
  const dbPath = join(root, 'cache', 'memory.db');
  const cfgPath = join(root, 'agent-memory.json');

  mkdirSync(join(kb, 'projects', 'demo-parts', 'decisions'), { recursive: true });
  mkdirSync(join(cad, 'parts', 'brackets', 'cable-clip', 'qa', 'iterations'), { recursive: true });
  mkdirSync(sessions, { recursive: true });

  writeFileSync(join(cad, 'platform.consumer.yaml'), 'platform:\n  root: ../workflow\n');
  writeFileSync(
    join(cad, 'parts', 'brackets', 'cable-clip', 'spec.yaml'),
    'part_id: brackets/cable-clip\ntitle: Demo PETG cable clip\ngeometry_kind: brep\nstatus: draft\n',
  );
  writeFileSync(
    join(cad, 'parts', 'brackets', 'cable-clip', 'qa', 'iterations', '2026-11-20-c1-i1.yaml'),
    [
      'schema: 1',
      'iteration_id: 2026-11-20-c1-i1',
      'part_id: brackets/cable-clip',
      'attempt_kind: coupon',
      'objective: Qualify 0.25 mm PETG snap clearance on Core One HF0.4',
      'artifact:',
      '  profiles:',
      '    filament: Generic PETG @COREONE HF0.4',
      '    machine: Prusa CORE One HF0.4 nozzle',
      '    process: 0.20mm SPEED @COREONE HF0.4',
      'outcome:',
      '  state: reported',
      '  checks:',
      '    - id: snap_fit',
      '      result: pass',
      '      observation: Snaps onto 8 mm cable channel cleanly.',
      'reports:',
      '  - by: Tester',
      '    at: "2026-11-20T18:00:00Z"',
      '    reading: works',
      '    said: Clip locks cleanly in PETG with zero wobble.',
      '    next_change: Freeze snap gap at 0.25 mm.',
    ].join('\n') + '\n',
  );
  // Historical retired-printer QA record
  writeFileSync(
    join(cad, 'parts', 'brackets', 'cable-clip', 'qa', 'iterations', '2026-06-01-old-i1.yaml'),
    [
      'schema: 1',
      'iteration_id: 2026-06-01-old-i1',
      'part_id: brackets/cable-clip',
      'printer: legacy-bed-slinger',
      'material: PETG',
      'outcome: tight',
      'verbatim: Needed 0.45 mm on legacy-bed-slinger.',
    ].join('\n') + '\n',
  );
  // Malformed YAML resilience test
  writeFileSync(
    join(cad, 'parts', 'brackets', 'cable-clip', 'qa', 'iterations', '2026-06-02-malformed.yaml'),
    'part_id: brackets/cable-clip\nnotes: [unterminated list\n',
  );

  writeFileSync(
    join(kb, 'projects', 'demo-parts', 'decisions', '2026-06-05-legacy-clip.md'),
    '---\ntype: decision\nproject: demo-parts\ndate: 2026-06-05\nstatus: superseded\nhardware_scope: legacy-bed-slinger\ntags: [legacy-bed-slinger]\n---\n# Old legacy snap rule\nUse 0.45 mm on legacy-bed-slinger.\n',
  );
  writeFileSync(
    join(kb, 'projects', 'demo-parts', 'decisions', '2026-11-21-core-one-clip.md'),
    '---\ntype: decision\nproject: demo-parts\ndate: 2026-11-21\nstatus: active\nsupersedes: 2026-06-05-legacy-clip\ntags: [core-one, petg]\n---\n# Core One PETG snap clearance\nUse 0.25 mm on Core One; supersedes [[2026-06-05-legacy-clip]].\n',
  );

  const sessionFile = join(sessions, '2026-11-20T17-00-00-000Z_demo123.jsonl');
  const lines = [
    JSON.stringify({ type: 'session', cwd: cad }),
    JSON.stringify({
      type: 'message',
      timestamp: '2026-11-20T17:01:00Z',
      message: {
        role: 'user',
        content: [
          { type: 'text', text: 'Increase the bracket flange thickness to 4.2 mm so it clears the mounting bolt.' },
          { type: 'image', data: 'BASE64_SHOULD_NOT_BE_INDEXED_ZZZZZZ' },
        ],
      },
    }),
    JSON.stringify({
      type: 'message',
      timestamp: '2026-11-20T17:02:00Z',
      message: {
        role: 'assistant',
        provider: 'demo-provider',
        model: 'demo-model',
        content: [
          { type: 'thinking', thinking: 'SECRET_THINKING_SKIPPED' },
          { type: 'text', text: 'Updated flange thickness to 4.2 mm in src/cable-clip.py.' },
          { type: 'toolCall', name: 'edit', arguments: { path: 'parts/brackets/cable-clip/src/cable-clip.py' } },
        ],
      },
    }),
    JSON.stringify({
      type: 'message',
      timestamp: '2026-11-20T17:02:05Z',
      message: { role: 'toolResult', content: [{ type: 'text', text: 'HUGE_TOOL_RESULT_SKIPPED' }] },
    }),
    JSON.stringify({
      type: 'compaction',
      timestamp: '2026-11-20T17:10:00Z',
      summary: 'Bracket flange thickness locked at 4.2 mm for bolt clearance.',
    }),
  ];
  writeFileSync(sessionFile, lines.join('\n') + '\n');

  writeFileSync(
    cfgPath,
    JSON.stringify({
      db_path: dbPath,
      notes_dirs: [kb],
      cad_repos: [cad],
      photos_files: [],
      sessions_dirs: [sessions],
      retired_printers: ['legacy-bed-slinger'],
    }),
  );

  return { root, cad, sessionFile, dbPath, cfgPath };
}

test('syncs KB + structured hardware evidence + stripped Pi JSONL with byte-offset append and read-only SQL', () => {
  const fx = makeFixture();
  try {
    const opts = { cwd: fx.cad, configPath: fx.cfgPath, dbPath: fx.dbPath };
    const s1 = syncMemory(opts, { full: true });
    assert.equal(s1.ok, true, s1.error);
    assert.equal(s1.data.counts.parts, 1);
    assert.equal(s1.data.counts.print_evidence, 4); // 1 report + 1 iteration + 1 legacy + 1 malformed fallback
    assert.equal(s1.data.counts.docs_sections, 2);
    assert.equal(s1.data.counts.doc_links, 1);
    assert.equal(s1.data.counts.session_events, 3); // user + assistant + compaction
    assert.equal(s1.data.parse_errors, 1); // malformed YAML tracked cleanly without aborting

    // Dict outcome must extract state string cleanly, not stringify the dict into reading
    const rdCheck = memorySql(
      "SELECT reading FROM print_evidence WHERE source_kind='qa_iteration' AND iteration_id='2026-11-20-c1-i1'",
      { ...opts, noSync: true },
    );
    assert.equal(rdCheck.ok, true);
    assert.equal(rdCheck.data.rows[0].reading, 'reported');

    // Verify base64, thinking, and toolResult were stripped
    for (const secret of ['BASE64_SHOULD_NOT_BE_INDEXED_ZZZZZZ', 'SECRET_THINKING_SKIPPED', 'HUGE_TOOL_RESULT_SKIPPED']) {
      const r = memorySearch({ query: secret, scope: 'sessions' }, { ...opts, noSync: true });
      assert.equal(r.ok, true);
      assert.equal(r.data.sessions.length, 0, `must not index ${secret}`);
    }

    // Default search excludes retired printer & superseded doc
    const searchRes = memorySearch({ query: 'snap', material: 'PETG' }, { ...opts, noSync: true });
    assert.equal(searchRes.ok, true);
    assert.ok(searchRes.data.evidence.every(e => e.printer !== 'legacy-bed-slinger'));
    assert.equal(searchRes.data.docs.length, 1);
    assert.match(formatSearchText(searchRes.data), /Core One PETG snap clearance/);

    // Explicit boolean keywords (OR / AND / NOT / NEAR) and hyphenated terms must never cause FTS5 syntax errors
    const orRes = memorySearch(
      { query: 'snap OR nonexistent-term OR VLAN 30 OR Wi-Fi NOT missing NEAR edge' },
      { ...opts, noSync: true },
    );
    assert.equal(orRes.ok, true, orRes.error);
    assert.ok(orRes.data.evidence.length >= 1);
    assert.ok(orRes.data.docs.length >= 1);

    // Historical toggle reveals both legacy evidence and superseded doc
    const histDocs = memorySearch({ query: 'snap', scope: 'docs', include_historical: true }, { ...opts, noSync: true });
    assert.equal(histDocs.data.docs.length, 2);
    const histEv = memorySearch({ query: '0.45', scope: 'evidence', include_historical: true }, { ...opts, noSync: true });
    assert.equal(histEv.data.evidence.length, 1);
    assert.equal(histEv.data.evidence[0].printer, 'legacy-bed-slinger');

    // Search Pi session and read verbatim turn window
    const sessRes = memorySearch({ query: 'flange 4.2', scope: 'sessions' }, { ...opts, noSync: true });
    assert.equal(sessRes.ok, true);
    assert.ok(sessRes.data.sessions.length >= 2);
    const sid = sessRes.data.sessions[0].session_id;
    const win = memorySessionWindow(sid, 1, 5, { ...opts, noSync: true });
    assert.equal(win.ok, true);
    assert.equal(win.data.turns.length, 3);
    assert.match(formatSessionWindowText(win.data), /4\.2 mm/);

    // Append new turn to live JSONL -> incremental sync appends via byte_offset without full reindex
    appendFileSync(
      fx.sessionFile,
      JSON.stringify({
        type: 'message',
        timestamp: '2026-11-20T17:20:00Z',
        message: { role: 'user', content: [{ type: 'text', text: 'Approved the chamfered rib profile.' }] },
      }) + '\n',
    );
    const s2 = syncMemory(opts);
    assert.equal(s2.ok, true);
    assert.equal(s2.data.appended_sessions, 1);
    assert.equal(s2.data.updated_files, 0);
    assert.equal(s2.data.counts.session_events, 4);

    const ribHit = memorySearch({ query: 'chamfered rib', scope: 'sessions' }, { ...opts, noSync: true });
    assert.equal(ribHit.data.sessions.length, 1);

    // Read-only SQL: SELECT works, mutating SQL / ATTACH / PRAGMA write denied
    const sqlOk = memorySql(
      "SELECT part_id, material, printer, reading FROM print_evidence WHERE is_historical=0 AND material='PETG'",
      { ...opts, noSync: true },
    );
    assert.equal(sqlOk.ok, true);
    assert.ok(sqlOk.data.row_count >= 1);

    for (const bad of [
      'DROP TABLE session_events',
      'DELETE FROM docs_sections',
      'UPDATE parts SET status="x"',
      'PRAGMA user_version=1',
      'SELECT 1; DROP TABLE parts',
    ]) {
      const r = memorySql(bad, { ...opts, noSync: true });
      assert.equal(r.ok, false, `must reject ${bad}`);
    }

    const st = memoryStatus({ ...opts, noSync: true });
    assert.equal(st.ok, true);
    assert.deepEqual(st.data.sources.retired_printers, ['legacy-bed-slinger']);

    const sch = memorySchema({ ...opts, noSync: true });
    assert.equal(sch.ok, true);
    assert.equal(sch.data.tables.session_events.rows, 4);
  } finally {
    rmSync(fx.root, { recursive: true, force: true });
  }
});
