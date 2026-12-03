export async function saveLocalFile({ name, type, load, isCurrent = () => true }) {
  if (typeof window.showSaveFilePicker === 'function') {
    let handle;
    try {
      handle = await window.showSaveFilePicker({ suggestedName: name, types: [type] });
    } catch (error) {
      if (error.name === 'AbortError') return;
      if (error.name !== 'SecurityError') throw error;
    }
    if (handle) {
      if (!isCurrent()) return;
      const file = await load();
      const stream = file instanceof Blob ? file.stream() : file.body;
      try {
        await stream.pipeTo(await handle.createWritable());
      } catch (error) {
        if (!stream.locked) await stream.cancel().catch(() => {});
        throw error;
      }
      return 'saved';
    }
  }

  if (!isCurrent()) return;
  const source = await load();
  const file = source instanceof Blob ? source : await source.blob();
  if (!isCurrent()) return;
  // On LAN HTTP the browser handles the download location using its defaults.
  const url = URL.createObjectURL(file);
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return 'downloaded';
}
