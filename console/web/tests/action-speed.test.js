import assert from 'node:assert/strict';
import test from 'node:test';
import { frameAtSpeed, frameAtOriginalSpeed } from '../src/action-speed.js';

test('applying a speed preserves the exact source duration across rounding', () => {
  const frame = { duration_ms: 15, positions: { 10: 2048 } };
  for (const percent of [50, 100, 133, 200, 1000]) {
    const scaled = frameAtSpeed(frame, percent);
    assert.equal(scaled.duration_ms, Math.round(1500 / percent));
    assert.deepEqual(frameAtOriginalSpeed(scaled, percent), frame);
  }
});

test('durations added or edited while scaled use the displayed milliseconds', () => {
  const scaled = frameAtSpeed({ duration_ms: 15 }, 200);
  scaled.duration_ms = 11;
  assert.equal(frameAtOriginalSpeed(scaled, 200).duration_ms, 22);
  assert.equal(frameAtOriginalSpeed({ duration_ms: 8 }, 200).duration_ms, 16);
});

test('out-of-range conversions leave the input available to correct or retry', () => {
  const frame = { duration_ms: 1 };
  assert.throws(() => frameAtSpeed(frame, 1000), /时长/);
  const edited = { duration_ms: 30000, originalDuration: 15 };
  assert.throws(() => frameAtOriginalSpeed(edited, 200), /时长/);
  assert.deepEqual(edited, { duration_ms: 30000, originalDuration: 15 });
});
