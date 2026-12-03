import assert from 'node:assert/strict';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { build } from 'vite';

test('the Save As window does not share the Studio workspace grid stylesheet', async () => {
  const root = fileURLToPath(new URL('../', import.meta.url));
  const { output } = await build({ root, logLevel: 'error', build: { write: false } });
  const files = new Map(output.map(asset => [asset.fileName, asset.source]));

  function stylesFor(page) {
    const links = files.get(page).matchAll(/href="\/([^"]+\.css)"/g);
    return Array.from(links, ([, name]) => files.get(name)).join('\n');
  }

  assert.ok(stylesFor('index.html').includes('.telemetry-layout'));
  assert.ok(!stylesFor('save.html').includes('.telemetry-layout'),
    'sharing the base grid lets Vite emit it after the action editor overrides');
});
