// The editor displays and exports the effective duration. Keep the exact source
// duration while speed is applied so rounding is reversible for untouched frames.
export function frameAtSpeed(frame, percent) {
  const duration = Math.round(frame.duration_ms * 100 / percent);
  return { ...frame, duration_ms: checkedDuration(duration), originalDuration: frame.duration_ms };
}

export function frameAtOriginalSpeed(frame, percent) {
  const { originalDuration, ...rest } = frame;
  if (originalDuration !== undefined && Math.round(originalDuration * 100 / percent) === frame.duration_ms) {
    return { ...rest, duration_ms: originalDuration };
  }
  // A new frame or an edit made at the applied speed is in displayed milliseconds.
  return { ...rest, duration_ms: checkedDuration(Math.round(frame.duration_ms * percent / 100)) };
}

function checkedDuration(value) {
  if (!Number.isInteger(value) || value < 1 || value > 30000) {
    throw new Error('应用速度后存在超出通用动作时长范围的帧');
  }
  return value;
}
