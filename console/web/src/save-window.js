import { setLocalizedText } from '../../../webpadd/web/language.js';

function connect() {
  if (!window.opener || !location.hash) return;
  const parent = new URL(location.hash.slice(1));
  if (parent.protocol !== 'http:' || parent.hostname !== location.hostname) return;
  const { port1: port, port2 } = new MessageChannel();
  const choose = document.getElementById('choose');
  const cancel = document.getElementById('cancel');
  const robot = document.getElementById('robot');
  let picker, handle;
  window.opener.postMessage('studio-save-file', parent.origin, [port2]);
  cancel.onclick = () => port.postMessage('cancel');
  robot.onclick = () => port.postMessage('robot');

  port.onmessage = async ({ data }) => {
    try {
      if (!picker) {
        picker = data.picker;
        if (data.title) {
          setLocalizedText(document.getElementById('title'), data.title);
          setLocalizedText(choose, '本机');
          robot.hidden = false;
        } else if (typeof window.showSaveFilePicker !== 'function') {
          return port.postMessage('unsupported');
        }
        document.getElementById('filename').textContent = picker.suggestedName;
        choose.disabled = false;
        choose.focus();
      } else if (handle && data instanceof Blob) {
        const writable = await handle.createWritable();
        await data.stream().pipeTo(writable);
        port.postMessage('saved');
      }
    } catch (error) { port.postMessage({ error: error.message }); }
  };
  choose.onclick = async () => {
    if (typeof window.showSaveFilePicker !== 'function') return port.postMessage('unsupported');
    choose.disabled = true;
    robot.disabled = true;
    try {
      handle = await window.showSaveFilePicker(picker);
      cancel.disabled = true;
      port.postMessage('load');
    } catch (error) {
      if (error.name === 'AbortError') port.postMessage('cancel');
      else if (error.name === 'SecurityError') port.postMessage('unsupported');
      else port.postMessage({ error: error.message });
    }
  };
}

connect();
