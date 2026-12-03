export async function saveLocalFile({ name, type, load, isCurrent = () => true }) {
  let handle;
  if (typeof window.showSaveFilePicker === 'function') {
    try {
      handle = await window.showSaveFilePicker({ suggestedName: name, types: [type] });
    } catch (error) {
      if (error.name === 'AbortError') return;
      if (error.name !== 'SecurityError') throw error;
    }
  }
  if (!handle) {
    const dialog = document.getElementById('local-save');
    dialog.returnValue = '';
    dialog.showModal();
    await new Promise(resolve => dialog.addEventListener('close', resolve, { once: true }));
    if (dialog.returnValue !== 'download') return;
  }
  if (!isCurrent()) return;

  const stream = await load();
  if (handle) {
    try {
      await stream.pipeTo(await handle.createWritable());
    } catch (error) {
      if (!stream.locked) await stream.cancel().catch(() => {});
      throw error;
    }
    return 'saved';
  }
  const url = URL.createObjectURL(await new Response(stream).blob());
  const link = document.createElement('a');
  link.href = url;
  link.download = name;
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
  return 'downloaded';
}
