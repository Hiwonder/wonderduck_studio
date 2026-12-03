import assert from 'node:assert/strict';
import test from 'node:test';
import { saveLocalFile } from '../src/local-save.js';

test('browser downloads preserve the MIME type of actions and model responses', async t => {
  const downloads = [];
  t.mock.method(URL, 'createObjectURL', file => {
    downloads.push(file);
    return 'blob:test';
  });
  t.mock.method(URL, 'revokeObjectURL', () => {});
  const window = globalThis.window;
  const document = globalThis.document;
  globalThis.window = {};
  globalThis.document = { createElement: () => ({ click() {} }) };
  t.after(() => {
    globalThis.window = window;
    globalThis.document = document;
  });

  const csv = new Blob(['servo:20\n2048\n'], { type: 'text/csv;charset=utf-8' });
  const model = new Response(Uint8Array.of(0, 255), {
    headers: { 'Content-Type': 'application/octet-stream' },
  });
  await saveLocalFile({ name: 'action.csv', load: () => csv });
  await saveLocalFile({ name: 'walk.onnx', load: () => model });
  assert.equal(downloads[0], csv);
  assert.equal(downloads[1].type, 'application/octet-stream');
  assert.deepEqual(new Uint8Array(await downloads[1].arrayBuffer()), Uint8Array.of(0, 255));
});
