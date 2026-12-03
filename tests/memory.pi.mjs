import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join, resolve } from 'node:path';
import test from 'node:test';
import { pathToFileURL } from 'node:url';

const piRoot = resolve(dirname(realpathSync(execFileSync('which', ['pi'], { encoding: 'utf8' }).trim())), '../..');
const { loadExtensions } = await import(pathToFileURL(join(piRoot, 'dist/core/extensions/loader.js')).href);
const manifest = JSON.parse(readFileSync('package.json', 'utf8'));

test('installed Pi extension: registers tools & /memory command, enforces trust boundary, searches notes + sessions', async t => {
  const ws = mkdtempSync(join(tmpdir(), 'pi-agent-memory-ext-'));
  const kb = join(ws, 'knowledge-base', 'projects', 'demo-app', 'decisions');
  const sessions = join(process.env.PI_CODING_AGENT_DIR, 'sessions', '--tmp-demo-app--');
  mkdirSync(kb, { recursive: true });
  mkdirSync(sessions, { recursive: true });
  t.after(() => rmSync(ws, { recursive: true, force: true }));

  writeFileSync(
    join(kb, '2026-11-10-token-cache.md'),
    '---\ntype: decision\nproject: demo-app\ndate: 2026-11-10\nstatus: active\ntags: [auth]\n---\n# OAuth refresh token rotation\nRotate refresh tokens on every exchange with a 30-second grace window.\n',
  );
  writeFileSync(
    join(sessions, '2026-11-11T10-00-00-000Z_s01.jsonl'),
    [
      JSON.stringify({ type: 'session', cwd: join(ws, 'projects', 'demo-app') }),
      JSON.stringify({
        type: 'message',
        timestamp: '2026-11-11T10:01:00Z',
        message: { role: 'user', content: [{ type: 'text', text: 'Keep the 30-second refresh grace window for mobile retries.' }] },
      }),
    ].join('\n') + '\n',
  );

  const loaded = await loadExtensions(
    manifest.pi.extensions.map(p => resolve(p)),
    ws,
  );
  assert.deepEqual(loaded.errors, []);

  const commands = new Map(loaded.extensions.flatMap(e => [...e.commands]));
  const tools = new Map(loaded.extensions.flatMap(e => [...e.tools]));
  for (const name of ['memory_search', 'memory_query', 'memory_read_session']) {
    assert.ok(tools.get(name)?.definition, `${name} tool must be registered`);
  }
  assert.ok(commands.get('memory'), '/memory command must be registered');

  const notices = [];
  let trusted = false;
  const ctx = {
    cwd: ws,
    isProjectTrusted: () => trusted,
    ui: { notify: (msg, level) => notices.push({ msg, level }) },
  };

  // Untrusted workspace must be rejected by both tools and command
  const deniedTool = await tools.get('memory_search').definition.execute('t0', { query: 'refresh' }, undefined, undefined, ctx);
  assert.equal(deniedTool.isError, true);
  assert.match(deniedTool.content[0].text, /untrusted/i);

  await commands.get('memory').handler('status', ctx);
  assert.match(notices.at(-1).msg, /untrusted/i);

  // Trusted workspace succeeds end-to-end
  trusted = true;
  const searchOut = await tools.get('memory_search').definition.execute('t1', { query: 'refresh grace' }, undefined, undefined, ctx);
  assert.notEqual(searchOut.isError, true);
  assert.match(searchOut.content[0].text, /OAuth refresh token rotation/);
  assert.match(searchOut.content[0].text, /30-second \[refresh\] \[grace\] window/);

  const sqlOut = await tools.get('memory_query').definition.execute(
    't2',
    { sql: "SELECT project, title FROM docs_sections WHERE note_type='decision'" },
    undefined,
    undefined,
    ctx,
  );
  assert.notEqual(sqlOut.isError, true);
  assert.match(sqlOut.content[0].text, /OAuth refresh token rotation/);

  const badSql = await tools.get('memory_query').definition.execute(
    't3',
    { sql: 'DELETE FROM docs_sections' },
    undefined,
    undefined,
    ctx,
  );
  assert.equal(badSql.isError, true);

  const sessOut = await tools.get('memory_read_session').definition.execute(
    't4',
    { session_id: 's01', from_seq: 1, to_seq: 5 },
    undefined,
    undefined,
    ctx,
  );
  assert.notEqual(sessOut.isError, true);
  assert.match(sessOut.content[0].text, /mobile retries/);

  // /memory slash commands
  for (const arg of ['status', 'sync', 'schema', 'search refresh', 'sql SELECT COUNT(*) AS n FROM docs_sections']) {
    const before = notices.length;
    await commands.get('memory').handler(arg, ctx);
    assert.ok(notices.length > before, `/memory ${arg} should emit a notification`);
    assert.notEqual(notices.at(-1).level, 'error', `/memory ${arg} failed: ${notices.at(-1).msg}`);
  }
});
