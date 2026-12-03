async function saveWithHttps(options) {
  const url = new URL('/save.html', location.href);
  url.protocol = 'https:';
  url.port = '9443';
  url.searchParams.set('lang', document.documentElement.lang === 'en' ? 'en' : 'zh');
  url.hash = location.origin;
  const popup = window.open(url, '_blank', 'popup,width=520,height=300');
  if (!popup) return 'unsupported';

  let port, closed;
  try {
    return await new Promise((resolve, reject) => {
      function connected(event) {
        if (event.source !== popup || event.origin !== url.origin ||
            event.data !== 'studio-save-file' || !event.ports[0]) return;
        window.removeEventListener('message', connected);
        port = event.ports[0];
        let loading = false;
        port.onmessage = async ({ data }) => {
          try {
            if (data === 'load' && !loading) {
              loading = true;
              if (!options.isCurrent()) return resolve();
              const file = await new Response(await options.load()).blob();
              if (popup.closed || !options.isCurrent()) return resolve();
              port.postMessage(file);
            } else if (data === 'saved' || data === 'unsupported') {
              resolve(data);
            } else if (data === 'cancel') {
              resolve();
            } else if (data?.error) {
              reject(new Error(data.error));
            }
          } catch (error) { reject(error); }
        };
        port.postMessage({ suggestedName: options.name, types: [options.type] });
      }
      window.addEventListener('message', connected);
      closed = setInterval(() => {
        if (popup.closed) {
          window.removeEventListener('message', connected);
          resolve();
        }
      }, 300);
    });
  } finally {
    clearInterval(closed);
    port?.close();
    popup.close();
  }
}

async function showSaveLink({ name, load, isCurrent }) {
  const file = await new Response(await load()).blob();
  if (!isCurrent()) return;
  const dialog = document.getElementById('local-save');
  const link = document.getElementById('local-save-link');
  const url = URL.createObjectURL(file);
  try {
    link.href = url;
    link.download = link.textContent = name;
    dialog.showModal();
    await new Promise(resolve => dialog.addEventListener('close', resolve, { once: true }));
  } finally {
    link.removeAttribute('href');
    URL.revokeObjectURL(url);
  }
}

export async function saveLocalFile({ name, type, load, isCurrent = () => true }) {
  const options = { name, type, load, isCurrent };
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
      const stream = await load();
      try {
        await stream.pipeTo(await handle.createWritable());
      } catch (error) {
        if (!stream.locked) await stream.cancel().catch(() => {});
        throw error;
      }
      return 'saved';
    }
  } else if (!window.isSecureContext && location.protocol === 'http:') {
    // A LAN HTTP page cannot open a native picker. Keep the editor and unsaved frames
    // in place and obtain the user's click in Studio's HTTPS window.
    const result = await saveWithHttps(options);
    if (result !== 'unsupported') return result;
  }
  if (isCurrent()) await showSaveLink(options);
}
