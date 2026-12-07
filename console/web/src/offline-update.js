import { setLocalizedText } from '../../../webpadd/web/language.js';
import './software-update-progress.css';

export function createOfflineUpdate($, request, headers, getLanguage) {
  const dialog = $('offline-update-dialog');
  const error = $('offline-update-error');
  const start = $('offline-update-start');
  const cancel = $('offline-update-cancel');
  const fields = ['source', 'build'].map(kind => ({
    kind, input: $(`offline-${kind}-file`), load: $(`offline-${kind}-load`),
    status: $(`offline-${kind}-status`), progress: $(`offline-${kind}-progress`),
    missing: kind === 'source' ? '请加载源码包' : '请加载构建包',
    uploaded: false, xhr: null,
  }));
  let resolveChoice, starting = false, job = null;

  function showError(message = '') {
    error.hidden = !message;
    setLocalizedText(error, message);
  }

  function upload(field, file) {
    field.xhr?.abort();
    field.uploaded = false;
    field.progress.hidden = false;
    field.progress.value = 0;
    field.status.textContent = file.name;
    showError();
    const xhr = new XMLHttpRequest();
    field.xhr = xhr;
    xhr.open('POST', `/api/software-update/package?kind=${field.kind}`);
    xhr.timeout = 15 * 60 * 1000;
    for (const [name, value] of Object.entries({ ...headers(), 'Content-Type': 'application/octet-stream' })) {
      xhr.setRequestHeader(name, value);
    }
    xhr.upload.onprogress = event => {
      if (event.lengthComputable) field.progress.value = event.loaded * 100 / event.total;
    };
    function finished(message) {
      if (field.xhr !== xhr) return;
      field.xhr = null;
      field.progress.hidden = true;
      field.uploaded = !message;
      if (message) {
        setLocalizedText(field.status, '上传失败');
        showError(message);
      } else {
        setLocalizedText(field.status, '已上传到设备');
        field.status.title = file.name;
      }
    }
    xhr.onload = () => {
      let result;
      try { result = JSON.parse(xhr.responseText); } catch { /* Request failed. */ }
      const ok = xhr.status === 200 && result?.uploaded === true;
      finished(ok ? '' : result?.error || '离线更新包上传中断，请重新加载');
    };
    xhr.onerror = xhr.ontimeout = () => finished('离线更新包上传中断，请重新加载');
    xhr.send(file);
  }

  for (const field of fields) {
    field.load.addEventListener('click', () => field.input.click());
    field.input.addEventListener('change', () => {
      const file = field.input.files[0];
      field.input.value = '';
      if (file) upload(field, file);
    });
  }
  dialog.addEventListener('cancel', event => {
    if (starting) event.preventDefault();
  });
  dialog.addEventListener('close', async () => {
    for (const field of fields) {
      const xhr = field.xhr;
      field.xhr = null;
      xhr?.abort();
    }
    if (!job) {
      try { await request('software-update', { action: 'offline-cancel', language: getLanguage() }); }
      catch { /* The device can expire the abandoned upload. */ }
    }
    resolveChoice(job);
  });
  start.addEventListener('click', async () => {
    if (fields.some(field => field.xhr)) {
      showError('请等待两个包上传完成');
      return;
    }
    const missing = fields.find(field => !field.uploaded);
    if (missing) {
      showError(missing.missing);
      return;
    }
    const startedAt = Date.now();
    starting = start.disabled = cancel.disabled = true;
    for (const field of fields) field.load.disabled = true;
    showError();
    setLocalizedText(start, '正在校验离线更新包');
    try {
      const accepted = await request('software-update', { action: 'offline-install', language: getLanguage() }, 155000);
      job = { jobId: accepted.job_id, version: accepted.version, startedAt, mode: 'offline' };
      dialog.close();
    } catch (failure) {
      showError(failure.message);
    } finally {
      starting = start.disabled = cancel.disabled = false;
      for (const field of fields) field.load.disabled = false;
      setLocalizedText(start, job ? '开始更新' : '继续');
    }
  });
  return async function choosePackages() {
    job = null;
    showError();
    setLocalizedText(start, '开始更新');
    for (const field of fields) {
      field.uploaded = false;
      field.progress.hidden = true;
      field.status.removeAttribute('title');
      setLocalizedText(field.status, '尚未选择文件');
    }
    try {
      const saved = await request('software-update', { action: 'offline-status', language: getLanguage() });
      for (const field of fields) {
        field.uploaded = saved[field.kind] === true;
        if (field.uploaded) setLocalizedText(field.status, '已上传到设备');
      }
    } catch (failure) {
      showError(failure.message);
    }
    dialog.showModal();
    return new Promise(resolve => { resolveChoice = resolve; });
  };
}
