import assert from 'node:assert/strict';
import { setImmediate as nextTurn } from 'node:timers/promises';
import test from 'node:test';
import { createServer } from 'vite';

// The editor only needs the table tree, event listeners and button attributes here.
class Element extends EventTarget {
  rows = [];
  dataset = {};
  classList = { toggle() {} };
  attributes = new Map();
  append(child) { this.rows.push(child); }
  replaceChildren() { this.rows = []; }
  setAttribute(name, value) { this.attributes.set(name, value); }
  querySelectorAll() { return []; }
}

test('clicking mirror again uses the position edited while the first reply was pending', async t => {
  const elements = new Map();
  function element(id) {
    if (!elements.has(id)) elements.set(id, new Element());
    return elements.get(id);
  }
  element('action-table').querySelector = element;
  globalThis.window = new EventTarget();
  globalThis.document = Object.assign(new EventTarget(), {
    readyState: 'loading', getElementById: element, querySelectorAll: () => [], createElement: () => new Element(),
  });
  globalThis.sessionStorage = { getItem: () => null };
  t.after(() => {
    delete globalThis.window;
    delete globalThis.document;
    delete globalThis.sessionStorage;
  });

  // Load the real editor with the same JSON modules as the browser build.
  const vite = await createServer({ configFile: false, server: { middlewareMode: true, ws: false, watch: null } });
  t.after(() => vite.close());
  const { createActionEditor } = await vite.ssrLoadModule('/src/action-editor.js');
  const requests = [], warnings = [];
  createActionEditor({
    request: (path, command) => new Promise(resolve => requests.push({ path, command, resolve })),
    context: () => ({ info: { joints: [{ id: 30 }] } }),
    servoPanel: { positions: () => ({ 30: 2040 }), layout: () => [[30, 0, 0]], scale: () => 100,
      setTargets() {}, setPlaybackPending() {} },
    iconsRefresh() {}, toast: message => warnings.push(message),
  });

  async function click(id) {
    element(id).dispatchEvent(new Event('click'));
    await nextTurn();
  }
  const input = () => element('tbody').rows[0].rows.flatMap(cell => cell.rows)
    .find(control => control.attributes.get('aria-label') === '第 1 帧 ID 30 位置');
  element('frame-duration').value = '15';
  await click('frame-add');
  await click('frame-mirror');
  assert.equal(requests[0].path, 'action-document');
  assert.equal(requests[0].command.operation, 'mirror');
  assert.deepEqual(requests[0].command.indices, [0]);
  assert.equal(requests[0].command.document.frames[0].positions[30], 2040);

  const draft = input();
  draft.value = '2100';
  // At the time of the response the input event has bubbled, but blur/change has not fired.
  element('tbody').dispatchEvent(new Event('input'));
  requests[0].resolve({ document: { frames: [{ positions: { 30: 2056 } }] } });
  await nextTurn();
  assert.equal(input(), draft);
  assert.equal(draft.value, '2100');
  assert.deepEqual(warnings, ['镜像期间动作已编辑，请重新镜像']);

  draft.dispatchEvent(new Event('change'));
  await click('frame-mirror');
  assert.equal(requests[1].command.document.frames[0].positions[30], 2100);
  requests[1].resolve({ document: { frames: [{ positions: { 30: 1996 } }] } });
  await nextTurn();
  assert.equal(Number(input().value), 1996);
  assert.equal(warnings.length, 1);
});
