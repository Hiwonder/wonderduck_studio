import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

test('the bundled Studio workspace overrides the base layout at desktop widths', async () => {
  const root = fileURLToPath(new URL('../', import.meta.url));
  const { output } = await build({ root, logLevel: 'error', build: { write: false } });
  const files = new Map(output.map(asset => [asset.fileName, asset.source]));
  const links = files.get('index.html').matchAll(/href="\/([^"]+\.css)"/g);
  const styles = Array.from(links, ([, name]) => files.get(name)).join('\n');
  const baseGrid = styles.indexOf('.telemetry-layout{display:grid');
  const actionGrid = styles.indexOf('.telemetry-layout{height:calc(100dvh - 24px)');
  assert.ok(baseGrid >= 0 && actionGrid > baseGrid);
  assert.ok(!files.has('save.html'));
});
