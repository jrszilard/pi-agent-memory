// Preload for test processes only. Never consult an installed user's cache, config, or sessions.
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const dir = mkdtempSync(join(tmpdir(), 'pi-agent-memory-test-home-'));
for (const k of Object.keys(process.env)) {
  if (/(?:API_KEY|ACCESS_TOKEN|AUTH_TOKEN)$/.test(k)) delete process.env[k];
}
process.env.HOME = dir;
process.env.PI_CODING_AGENT_DIR = join(dir, 'agent');
mkdirSync(process.env.PI_CODING_AGENT_DIR, { mode: 0o700 });
process.env.PI_OFFLINE = '1';
process.on('exit', () => rmSync(dir, { recursive: true, force: true }));
