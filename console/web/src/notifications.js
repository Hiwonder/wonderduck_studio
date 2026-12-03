import { setLocalizedAttribute, setLocalizedText } from '../../../webpadd/web/language.js';
import { friendlyErrorMessage } from './user-messages.js';

export function createNotifications(container) {
  const notices = new Map();
  const rows = new Map();
  let nextId = 0;

  // A message has one visible row, with independent lifetimes for its sources.
  function renderMessage(message) {
    const matching = [...notices.values()].filter(notice => notice.message === message);
    let row = rows.get(message);
    if (!matching.length) {
      row?.remove();
      rows.delete(message);
    } else {
      if (!row) {
        row = document.createElement('div');
        row.className = 'toast-row';
        const label = document.createElement('span');
        label.className = 'toast-message';
        setLocalizedText(label, message);
        const close = document.createElement('button');
        close.type = 'button';
        close.className = 'toast-close';
        close.textContent = '×';
        setLocalizedAttribute(close, 'aria-label', '关闭提示');
        close.addEventListener('click', () => {
          for (const notice of notices.values()) {
            if (notice.message === message) removeNotice(notice);
          }
          renderMessage(message);
        });
        row.append(label, close);
        rows.set(message, row);
        container.hidden = false;
        container.append(row);
        container.scrollTop = container.scrollHeight;
      }
      row.classList.toggle('error', matching.some(notice => notice.error));
      row.toggleAttribute('data-routine', matching.every(notice => notice.routine && !notice.error));
    }
    container.hidden = rows.size === 0;
  }

  function removeNotice(notice) {
    clearTimeout(notice.timer);
    notices.delete(notice.id);
  }

  function dismiss(id) {
    const notice = notices.get(id);
    if (!notice) return;
    removeNotice(notice);
    renderMessage(notice.message);
  }

  function toast(message, error = false, { routine = false, source = null, workspace = null } = {}) {
    if (!message) return;
    message = String(message).trim();
    if (!message || message === '工作区已切换，请重新操作') return;
    if (error) message = friendlyErrorMessage(message);

    const previous = [...notices.values()].find(item => item.workspace === workspace && (source
      ? item.source === source
      : !item.source && item.message === message && item.error === error));
    if (previous) removeNotice(previous);

    const id = ++nextId;
    const timer = setTimeout(() => dismiss(id), error ? 7000 : 3000);
    notices.set(id, { id, message, error, routine, source, workspace, timer });
    if (previous && previous.message !== message) renderMessage(previous.message);
    renderMessage(message);
    return id;
  }

  toast.dismiss = dismiss;
  toast.clearSource = (source, workspace = null) => {
    const notice = [...notices.values()].find(item => item.source === source && item.workspace === workspace);
    if (notice) dismiss(notice.id);
  };
  toast.clearWorkspace = workspace => {
    for (const notice of notices.values()) {
      if (notice.workspace === workspace) dismiss(notice.id);
    }
  };
  return toast;
}
