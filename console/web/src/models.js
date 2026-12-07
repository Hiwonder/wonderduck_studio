import { getLanguage, onLanguageChange } from '../../../webpadd/web/language.js';
import { saveLocalFile } from './local-save.js';

const modelLabels = {
  walk: '行走（velocity）', velstand: '行走与站立（velstand）', stand: '站立（stand）', sitstand: '坐立（sitstand）',
  ground_pick: '地面拾取（ground_pick）', kick_left: '左踢（ball_kick_left）',
  kick_right: '右踢（ball_kick_right）', roulade: '翻滚', headstand: '倒立',
};
// Also send the fixed address for compatibility with an already running console.
const ONLINE_MODEL_DIRECTORY = 'https://wonderrl.hiwonder.com.cn/download/WonderDuck/';

function modelName(model) {
  return model ? (modelLabels[model.id] || model.name || model.id) : '--';
}

function sizeText(size) {
  if (!Number.isFinite(size) || size < 0) return '--';
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KiB`;
  return `${(size / (1024 * 1024)).toFixed(1)} MiB`;
}

export function createModelControls({ request, requestHeaders, refreshSession, confirmAction, toast, supportsUpdates, supportsOnline }) {
  const element = id => document.getElementById(`models-${id}`);
  let active = false, generation = 0, readSequence = 0;
  let models = [], selectedId = '', loading = false, operation = '';
  let supportsCustom = false;
  let pending = [];
  let selectionSlot = '';
  let onlineJob = null, onlineReady = false, onlineStarting = false, onlinePolling = false;
  let onlineTimer = null, onlineSequence = 0, onlineError = '';
  const current = value => active && generation === value;
  const selected = () => models.find(model => model.id === selectedId);
  const canRestore = model => model?.id === 'velstand' ? model.loaded : !!model?.default_path && !model.default_error;

  function optionText(model) {
    const name = modelName(model);
    const customEnglish = !Object.hasOwn(modelLabels, model.id) && getLanguage() === 'en';
    const status = model.active ? (customEnglish ? ' (Running)' : '（运行中）')
      : model.loaded === false ? (customEnglish ? ' (Not loaded)' : '（未加载）') : '';
    return `${name}${status}`;
  }

  onLanguageChange(() => {
    for (const option of element('select').options) {
      const model = models.find(item => item.id === option.value);
      if (model && !Object.hasOwn(modelLabels, model.id)) option.textContent = optionText(model);
    }
  });

  function updateControls() {
    const model = selected(), busy = loading || !!operation || onlineStarting || onlineJob?.state === 'running';
    element('refresh').disabled = busy;
    element('refresh').querySelector('span').textContent = loading ? '刷新中' : '刷新';
    element('export').disabled = busy || !model?.loaded || !model.sha256 || !!model.error;
    element('export').querySelector('span').textContent = operation === 'export' ? '导出中' : '导出';
    element('delete').disabled = busy || !supportsUpdates() || model?.deletable !== true;
    element('delete').querySelector('span').textContent = operation === 'delete' ? '删除中' : '删除';
    element('select').disabled = busy || !models.length;
    element('choose').disabled = busy || !model || !supportsUpdates();
    element('custom').disabled = busy || !supportsCustom || !supportsUpdates();
    element('file').disabled = selectionSlot === 'custom' ? element('custom').disabled : element('choose').disabled;
    element('apply').disabled = busy || !supportsUpdates() || !pending.length;
    for (const button of element('pending-items').querySelectorAll('button')) {
      button.disabled = busy || !supportsUpdates();
    }
    element('apply').querySelector('span').textContent = operation === 'pending' ? '更新中' : '应用更新';
    element('filename').hidden = operation !== 'stage';
    element('restore').disabled = busy || !supportsUpdates() || !canRestore(model);
    element('restore').querySelector('span').textContent = operation === 'restore' ? '恢复中' : '恢复默认';
    element('restore-all').disabled = busy || !supportsUpdates() || !models.some(canRestore);
    element('restore-all').querySelector('span').textContent = operation === 'restore-all' ? '恢复中' : '全部恢复默认';
    element('online-update').disabled = busy || !supportsOnline() || !onlineReady;
    element('online-update').querySelector('span').textContent = onlineJob?.state === 'running' ? '更新中' : onlineStarting ? '检查中' : '在线更新';
    element('online-hint').textContent = !supportsUpdates() ? '模型更新需要重启控制台服务后启用'
      : !supportsOnline() ? '在线更新需要重启控制台服务后启用'
      : onlineError ? `更新状态读取失败，正在重试：${onlineError}` : '';
  }

  function renderPending(items) {
    const next = Array.isArray(items) ? items : [];
    if (JSON.stringify(next) === JSON.stringify(pending)) return;
    pending = next;
    element('pending').hidden = !pending.length;
    const rows = pending.map(item => {
      const row = document.createElement('li');
      const label = document.createElement('span');
      label.textContent = item.id.startsWith('custom_') ? '自定义模型' : modelLabels[item.id] || item.id;
      const filename = document.createElement('span');
      filename.setAttribute('data-i18n-skip', '');
      filename.textContent = item.name;
      const discard = document.createElement('button');
      discard.type = 'button';
      discard.className = 'secondary';
      discard.textContent = '取消暂存';
      discard.addEventListener('click', () => discardPending(item));
      row.append(label, document.createElement('br'), filename, ' ', discard);
      return row;
    });
    element('pending-items').replaceChildren(...rows);
  }

  function onlineItemText(item) {
    const labels = { waiting: '等待中', downloading: '下载中', downloaded: '已下载，等待更新', applying: '校验并更新中',
      applied: '已更新', unchanged: '内容相同，无需更新', failed: '失败',
      uncertain: '结果未知，请刷新模型列表确认', not_started: '未执行' };
    let detail = labels[item.state] || item.state;
    if (item.state === 'downloading') {
      detail += `（${sizeText(item.downloaded)}${Number.isFinite(item.total) ? ` / ${sizeText(item.total)}` : ''}）`;
    }
    return `${item.filename}：${detail}${item.error ? `：${item.error}` : ''}`;
  }

  function showVersionNotice(compatibility) {
    if (compatibility.status === 'compatible') return false;
    let title, message;
    if (compatibility.status === 'hardware_incompatible') {
      title = '无可用更新';
      message = '当前没有适用于本机硬件的模型更新。';
    } else if (compatibility.status === 'image_too_old') {
      title = '需要先更新镜像';
      message = `有最新模型可更新，但当前镜像版本 ${compatibility.current.image_version} 低于要求的 ${compatibility.required.image_version}，请先更新镜像。`;
    } else throw new Error('服务器返回的版本检查结果无效');
    element('result-title').textContent = title;
    const row = document.createElement('li');
    row.textContent = message;
    element('result-items').replaceChildren(row);
    const dialog = element('online-result');
    if (!dialog.open) dialog.showModal();
    return true;
  }

  function renderOnline(job) {
    onlineJob = job;
    const section = element('online-progress');
    section.hidden = !job || job.state === 'finished';
    if (job) {
      const finished = new Set(['applied', 'unchanged', 'failed', 'uncertain']);
      const done = job.items.filter(item => finished.has(item.state)).length;
      const currentItem = job.items.find(item => ['downloading', 'applying'].includes(item.state));
      const progress = job.items.reduce((sum, item) => sum + (finished.has(item.state) ? 1
        : item.state === 'applying' ? .95 : item.state === 'downloaded' ? .5
          : item.state === 'downloading' && item.total > 0 ? .5 * Math.min(1, item.downloaded / item.total) : 0), 0);
      const rest = { requesting: '准备休息', resting: '机器人休息中', rested: '休息已完成',
        policy_stopped: '策略已停用', policy_disabled: '休息未完成，策略已停用',
        failed: '休息未完成' }[job.rest?.state] || '休息状态未知';
      const pending = job.items.some(item => item.state === 'downloaded');
      const current = job.resume?.state === 'starting' ? '初始化并开启策略'
        : currentItem ? onlineItemText(currentItem)
        : pending ? (['rested', 'policy_stopped', 'policy_disabled'].includes(job.rest?.state) ? '准备更新已下载模型' : '等待机器人就绪')
          : '准备中';
      element('online-summary').textContent = `${rest}；当前：${current}；已处理 ${done} / ${job.items.length} 项`;
      element('online-bar').max = job.items.length;
      element('online-bar').value = progress;
      if (job.state === 'finished' && active && sessionStorage.getItem('models-online-result') !== job.id) {
        element('result-title').textContent = '模型更新结果';
        const result = element('result-items');
        const rows = job.items.map(item => {
          const row = document.createElement('li');
          row.textContent = onlineItemText(item);
          return row;
        });
        if (job.resume) {
          const row = document.createElement('li');
          row.textContent = job.resume.state === 'started' ? '机器人已初始化并开启策略'
            : `机器人未自动启动：${job.resume.error || '启动状态未确认'}`;
          rows.push(row);
        }
        result.replaceChildren(...rows);
        sessionStorage.setItem('models-online-result', job.id);
        const dialog = element('online-result');
        if (!dialog.open) dialog.showModal();
      }
    }
    updateControls();
  }

  function scheduleOnlinePoll(delay = 1000) {
    clearTimeout(onlineTimer);
    if (active && supportsOnline()) onlineTimer = setTimeout(pollOnline, delay);
  }

  async function pollOnline() {
    if (!active || !supportsOnline()) return;
    if (onlinePolling || onlineStarting) { scheduleOnlinePoll(); return; }
    const sequence = onlineSequence, previous = onlineJob;
    const modelSequence = readSequence;
    onlinePolling = true;
    try {
      const data = await request('models/online');
      if (!active || sequence !== onlineSequence) return;
      if (data.job !== null && (!data.job || !Array.isArray(data.job.items)
          || !['running', 'finished'].includes(data.job.state))) throw new Error('更新状态格式不正确');
      onlineReady = true;
      onlineError = '';
      if (!loading && !operation && modelSequence === readSequence) renderPending(data.pending);
      renderOnline(data.job);
      if (data.job?.state === 'finished' && previous?.state === 'running') refresh();
    } catch (error) {
      if (active && sequence === onlineSequence) {
        onlineReady = false;
        onlineError = error.message;
        updateControls();
      }
    } finally {
      onlinePolling = false;
      if (active) scheduleOnlinePoll(onlineJob?.state === 'running' ? 700 : 3000);
    }
  }

  function renderDetails() {
    const model = selected();
    element('loaded').textContent = typeof model?.loaded === 'boolean' ? (model.loaded ? '已加载' : '未加载') : '--';
    element('default').textContent = typeof model?.is_default === 'boolean' ? (model.is_default ? '相同' : '不同') : '--';
    element('version').textContent = model?.loaded ? model.model_version || '未知' : '--';
    element('size').textContent = sizeText(model?.size);
    element('name').toggleAttribute('data-i18n-skip', !!model?.original_name);
    element('name').textContent = model ? model.original_name || '原文件名未保留' : '--';
    element('path').textContent = model?.path || '--';
    element('entrypoint').textContent = model?.policy_entrypoint || '--';
    element('default-name').textContent = model?.id === 'velstand' ? '空槽位'
      : model ? (model.default_path ? '原文件名未保留' : '未配置') : '--';
    element('default-path').toggleAttribute('data-i18n-skip', !!model?.default_path);
    element('default-path').textContent = model ? model.default_path || '未配置' : '--';
    element('default-size').textContent = sizeText(model?.default_size);
    element('default-sha256').textContent = model?.default_sha256 || '--';
    element('default-error-row').hidden = !model?.default_error;
    element('default-error').textContent = model?.default_error || '';
    element('sha256').textContent = model?.sha256 || '--';
    element('error-row').hidden = !model?.error;
    element('error').textContent = model?.error || '';
    updateControls();
  }

  function renderList(emptyLabel = '没有已加载的模型') {
    const select = element('select');
    select.replaceChildren();
    if (!models.length) {
      const option = document.createElement('option');
      option.value = '';
      option.textContent = emptyLabel;
      select.append(option);
    }
    for (const model of models) {
      const option = document.createElement('option');
      option.value = model.id;
      // Model names supplied by the device are user content, even if they
      // happen to match a translated application label.
      option.toggleAttribute('data-i18n-skip', !Object.hasOwn(modelLabels, model.id));
      option.textContent = optionText(model);
      select.append(option);
    }
    select.value = selectedId;
    renderDetails();
  }

  async function refresh() {
    if (!active || operation) return;
    const requestGeneration = generation, sequence = ++readSequence;
    loading = true;
    updateControls();
    try {
      const data = await request('models');
      if (!current(requestGeneration) || sequence !== readSequence) return;
      if (!Array.isArray(data.models) || data.models.some(model => !model || typeof model.id !== 'string' || !model.id)) {
        throw new Error('模型列表格式不正确');
      }
      models = data.models;
      supportsCustom = data.supports_custom_models === true;
      renderPending(data.pending);
      const nextId = models.some(model => model.id === selectedId) ? selectedId : models[0]?.id || '';
      selectedId = nextId;
      renderList();
    } catch (error) {
      if (!current(requestGeneration) || sequence !== readSequence) return;
      models = [];
      supportsCustom = false;
      selectedId = '';
      renderList('模型列表不可用');
      toast(`模型列表读取失败：${error.message}`, true);
    } finally {
      if (current(requestGeneration) && sequence === readSequence) {
        loading = false;
        updateControls();
      }
    }
  }

  async function writeModel(path, data, { binary = false } = {}) {
    const headers = requestHeaders();
    if (binary) headers['Content-Type'] = 'application/octet-stream';
    const body = binary ? data : JSON.stringify(data);
    let response, result;
    try {
      response = await fetch(path, { method: 'POST', headers, body, cache: 'no-store' });
      result = await response.json();
    } catch {
      throw Object.assign(new Error('连接中断，请刷新模型列表确认'), { uncertain: true });
    }
    if (!response.ok) {
      if (response.status === 403 && result?.code === 'invalid_session') {
        await refreshSession();
        throw new Error('服务已重启，控制会话正在恢复');
      }
      const message = typeof result?.error === 'string' && result.error ? result.error : `HTTP ${response.status}`;
      throw Object.assign(new Error(message), { uncertain: result?.uncertain === true || response.status >= 500 });
    }
    return result;
  }

  function incompleteResult() {
    return Object.assign(new Error('服务返回的结果不完整，请刷新模型列表确认'), { uncertain: true });
  }

  function showModelFailures(title, failed) {
    element('result-title').textContent = title;
    element('result-items').replaceChildren(...modelFailureRows(failed));
    const dialog = element('online-result');
    if (!dialog.open) dialog.showModal();
  }

  function modelFailureRows(failed) {
    return failed.map(item => {
      const row = document.createElement('li');
      row.textContent = `${modelLabels[item.id] || item.id} · ${item.error}`;
      return row;
    });
  }

  async function confirmOnlineModels(updates, failed) {
    const details = document.createElement('div');
    const choices = document.createElement('div');
    choices.className = 'models-update-choices';
    const switches = updates.map(item => {
      const row = document.createElement('label');
      row.className = 'torque-switch models-update-choice';
      const description = document.createElement('span');
      description.className = 'models-update-description';
      const name = document.createElement('span');
      name.textContent = modelLabels[item.slot] || item.filename;
      const version = document.createElement('small');
      version.setAttribute('data-i18n-skip', '');
      const english = getLanguage() === 'en';
      const unknown = english ? 'Unknown' : '未知';
      const currentVersion = item.current_version || unknown;
      const remoteVersion = item.version || unknown;
      const warning = item.version_status === 'same_version_changed'
        ? (english ? ' · Same version, different file' : ' · 版本相同，文件不同')
        : item.version_status === 'unknown'
          ? (english ? ' · Version unknown, may downgrade' : ' · 版本未知，可能降级') : '';
      version.textContent = english
        ? `Installed ${currentVersion} → Online ${remoteVersion}${warning}`
        : `当前 ${currentVersion} → 在线 ${remoteVersion}${warning}`;
      description.append(name, version);
      const toggle = document.createElement('input');
      toggle.type = 'checkbox';
      toggle.setAttribute('role', 'switch');
      toggle.checked = item.default_selected === true;
      row.append(description, toggle);
      choices.append(row);
      return toggle;
    });
    details.append(choices);
    if (failed.length) {
      const errors = document.createElement('ul');
      errors.className = 'models-update-check-errors';
      errors.append(...modelFailureRows(failed));
      details.append(errors);
    }
    const confirmed = await confirmAction('在线更新',
      '选择要更新的模型。策略运行时，机器人会先休息，更新后再启动。',
      { details, canConfirm: () => switches.some(toggle => toggle.checked) });
    return confirmed ? Object.fromEntries(updates
      .filter((_, index) => switches[index].checked)
      .map(({ slot, sha256, current_sha256, version, current_version, version_status }) => [slot, {
        sha256, current_sha256, version, current_version, allow_unknown: version_status !== 'upgrade',
      }])) : null;
  }

  async function discardPending(item) {
    if (!active || loading || operation || !supportsUpdates() || onlineStarting || onlineJob?.state === 'running') return;
    const requestGeneration = generation;
    operation = 'discard';
    ++readSequence;
    updateControls();
    try {
      const result = await writeModel('/api/models/discard-pending', { slot: item.id, sha256: item.sha256 });
      if (result?.status !== 'discarded' || result.id !== item.id) throw incompleteResult();
      if (current(requestGeneration)) renderPending(pending.filter(entry => entry !== item));
    } catch (error) {
      if (current(requestGeneration)) toast(error.message, true);
    } finally {
      operation = '';
      if (active) { refresh(); scheduleOnlinePoll(0); }
      else updateControls();
    }
  }

  async function applyPending() {
    if (!active || element('apply').disabled || !pending.length) return;
    const expected = Object.fromEntries(pending.map(item => [item.id, item.sha256]));
    const requestGeneration = generation;
    if (!await confirmAction('应用更新', '应用全部待更新模型。策略运行时，机器人会先休息，更新后再启动。是否继续？')
        || !current(requestGeneration) || element('apply').disabled) return;
    operation = 'pending';
    ++readSequence;
    updateControls();
    try {
      const result = await writeModel('/api/models/apply-pending', { pending: expected });
      if (!Array.isArray(result?.items) || result.items.length !== Object.keys(expected).length
          || result.items.some(item => !Object.hasOwn(expected, item.id) || !['applied', 'unchanged', 'failed'].includes(item.status))) {
        throw incompleteResult();
      }
      if (!active) return;
      const failed = result.items.filter(item => item.status === 'failed');
      if (failed.length) {
        showModelFailures('部分模型未应用', failed);
      } else {
        toast(result.policy_restarted === false ? '模型已更新，休息未完成，策略保持停用' : '待更新模型已全部应用');
      }
    } catch (error) {
      if (active) toast(error.uncertain ? `请刷新模型列表确认：${error.message}` : `模型更新失败：${error.message}`, true);
    } finally {
      operation = '';
      if (active) refresh();
      else updateControls();
    }
  }

  async function stageFile(file, devicePath) {
    const slot = selectionSlot;
    selectionSlot = '';
    element('file').value = '';
    const button = slot === 'custom' ? element('custom') : element('choose');
    if (!active || !slot || button.disabled) return;
    operation = 'stage';
    ++readSequence;
    element('filename').textContent = '正在暂存模型';
    updateControls();
    try {
      const result = devicePath
        ? await writeModel('/api/models/stage-device', { slot, path: devicePath })
        : await writeModel(`/api/models/stage?${new URLSearchParams({ slot, name: file.name })}`, file, { binary: true });
      const id = result?.model?.id;
      if (result?.status !== 'staged' || (slot === 'custom' ? !/^custom_[0-9a-f]{32}$/.test(id) : id !== slot)) {
        throw incompleteResult();
      }
      if (active) toast('模型已加入待应用列表');
    } catch (error) {
      if (active) toast(error.uncertain ? `请刷新模型列表确认：${error.message}` : `模型暂存失败：${error.message}`, true);
    } finally {
      operation = '';
      if (active) refresh();
      else updateControls();
    }
  }

  async function exportModel() {
    if (!active || element('export').disabled) return;
    const model = selected(), requestGeneration = generation;
    operation = 'export';
    updateControls();
    try {
      const outcome = await saveLocalFile({
        name: model.original_name || model.id + '.onnx',
        type: { description: 'ONNX', accept: { 'application/octet-stream': ['.onnx'] } },
        isCurrent: () => current(requestGeneration),
        async load() {
          const query = new URLSearchParams({ slot: model.id, sha256: model.sha256 });
          const response = await fetch('/api/models/export?' + query, { headers: requestHeaders(), cache: 'no-store' });
          if (!response.ok) {
            const data = await response.json();
            if (response.status === 403 && data?.code === 'invalid_session') {
              await refreshSession();
              throw new Error('服务已重启，控制会话正在恢复');
            }
            throw new Error(data?.error || `HTTP ${response.status}`);
          }
          if (response.headers.get('Content-Type') !== 'application/octet-stream' || !response.body) {
            throw new Error('服务未返回模型文件');
          }
          return response;
        },
      });
      if (outcome === 'saved' && current(requestGeneration)) toast('模型已保存到本机');
    } catch (error) {
      if (current(requestGeneration)) toast(`模型导出失败：${error.message}`, true);
    } finally {
      operation = '';
      updateControls();
    }
  }

  async function deleteModel() {
    const model = selected(), button = element('delete'), requestGeneration = generation;
    if (!active || button.disabled || model?.deletable !== true) return;
    const details = document.createElement('p');
    details.textContent = modelName(model);
    details.setAttribute('data-i18n-skip', '');
    const confirmed = await confirmAction('删除自定义模型', '确定删除所选自定义模型？', { details });
    if (!confirmed || !current(requestGeneration) || button.disabled || selected() !== model) return;
    operation = 'delete';
    ++readSequence;
    updateControls();
    try {
      const result = await writeModel('/api/models/delete', { slot: model.id, sha256: model.sha256 });
      if (result?.status !== 'deleted' || result.id !== model.id) throw incompleteResult();
      if (current(requestGeneration)) toast(result.policy_restarted === false
        ? '自定义模型已删除，策略保持停用' : '自定义模型已删除');
    } catch (error) {
      if (current(requestGeneration)) toast(error.uncertain ? `请刷新模型列表确认：${error.message}`
        : `删除模型失败：${error.message}`, true);
    } finally {
      operation = '';
      if (active) refresh();
      else updateControls();
    }
  }

  async function restoreModel() {
    const model = selected();
    if (!active || element('restore').disabled || !canRestore(model)) return;
    operation = 'restore';
    ++readSequence;
    updateControls();
    try {
      const result = await writeModel('/api/models/restore', { slot: model.id });
      if (!['applied', 'unchanged'].includes(result?.status) || result.model?.id !== model.id) throw incompleteResult();
      const outcome = result.status === 'unchanged'
        ? '当前已是默认模型，已跳过恢复'
        : model.id === 'velstand' ? '已清空 velstand，恢复原有行走和站立策略' : '已恢复默认模型';
      if (active) toast(result.policy_restarted === false
        ? `${outcome}，休息未完成，策略保持停用`
        : result.status !== 'unchanged' && result.policy_restarted === true
          ? `${outcome}，机器人已初始化并开启策略` : outcome);
    } catch (error) {
      if (active) toast(error.uncertain ? `请刷新模型列表确认：${error.message}`
        : `恢复默认失败：${error.message}`, true);
    } finally {
      operation = '';
      updateControls();
      if (active) refresh();
    }
  }

  async function restoreAllModels() {
    const button = element('restore-all');
    if (!active || button.disabled) return;
    const requestGeneration = generation;
    const confirmed = await confirmAction('全部恢复默认',
      '将所有模型槽位恢复为默认版本。策略运行时，机器人会先休息，恢复后再启动。是否继续？');
    if (!confirmed || !current(requestGeneration) || button.disabled) return;
    operation = 'restore-all';
    ++readSequence;
    updateControls();
    try {
      const result = await writeModel('/api/models/restore-all', {});
      if (!Array.isArray(result?.items) || !result.items.length
          || result.items.some(item => typeof item?.id !== 'string' || !['applied', 'unchanged', 'failed'].includes(item.status))) {
        throw incompleteResult();
      }
      if (!current(requestGeneration)) return;
      const failed = result.items.filter(item => item.status === 'failed');
      const policyDisabled = result.policy_restarted === false;
      if (failed.length) {
        if (policyDisabled) failed.push({ id: '运动策略', error: '休息未完成，策略保持停用' });
        showModelFailures('部分模型未恢复', failed);
      } else if (policyDisabled) {
        toast('已恢复所有默认模型，休息未完成，策略保持停用');
      } else {
        toast(result.items.some(item => item.status === 'applied') ? '已恢复所有默认模型' : '所有模型均已是默认版本');
      }
    } catch (error) {
      if (current(requestGeneration)) toast(error.uncertain ? `请刷新模型列表确认：${error.message}`
        : `恢复默认失败：${error.message}`, true);
    } finally {
      operation = '';
      if (active) refresh();
      else updateControls();
    }
  }

  element('select').addEventListener('change', event => {
    selectedId = event.target.value;
    renderDetails();
  });
  function chooseModel(slot, title) {
    selectionSlot = slot;
    element('location-title').textContent = title;
    updateControls();
    element('location').showModal();
  }
  element('choose').addEventListener('click', () => chooseModel(selectedId, '离线更新'));
  element('custom').addEventListener('click', () => chooseModel('custom', '自定义模型'));
  element('local').addEventListener('click', () => {
    element('location').close();
    element('file').click();
  });
  element('device').addEventListener('click', () => {
    element('location').close();
    const deviceFiles = new Set(models.flatMap(model => [model.path, model.default_path]).filter(Boolean));
    element('device-files').replaceChildren(new Option('请选择文件', ''),
      ...[...deviceFiles].map(path => {
        const option = new Option(path.split('/').slice(-2).join('/'), path);
        option.setAttribute('data-i18n-skip', '');
        return option;
      }));
    element('device-path').value = '';
    const picker = element('device-picker');
    picker.returnValue = '';
    picker.showModal();
  });
  element('device-files').addEventListener('change', event => {
    element('device-path').value = event.target.value;
  });
  element('device-picker').addEventListener('close', () => {
    if (!active || element('device-picker').returnValue !== 'ok') return;
    const path = element('device-path').value.trim();
    if (path) stageFile(null, path);
  });
  element('file').addEventListener('change', () => {
    const file = element('file').files[0];
    if (file) stageFile(file);
  });
  element('refresh').addEventListener('click', refresh);
  element('export').addEventListener('click', exportModel);
  element('delete').addEventListener('click', deleteModel);
  element('apply').addEventListener('click', applyPending);
  element('restore').addEventListener('click', restoreModel);
  element('restore-all').addEventListener('click', restoreAllModels);
  element('online-update').addEventListener('click', async () => {
    if (!active || !supportsOnline() || !onlineReady || loading || operation || onlineStarting
        || onlineJob?.state === 'running') return;
    const requestGeneration = generation;
    onlineStarting = true;
    onlineSequence++;
    clearTimeout(onlineTimer);
    updateControls();
    let starting = false;
    try {
      const preview = await request('models/online/check', { url: ONLINE_MODEL_DIRECTORY }, 150000);
      if (!current(requestGeneration) || showVersionNotice(preview)) return;
      if (!Array.isArray(preview.updates) || !Array.isArray(preview.failed)) {
        throw new Error('服务返回的更新列表不完整');
      }
      // A matching server digest can identify an already-loaded model's version.
      await refresh();
      if (!current(requestGeneration)) return;
      if (!preview.updates.length) {
        if (preview.failed.length) showModelFailures('模型更新检查失败', preview.failed);
        else toast('所有可检测的模型均已是最新版本');
        return;
      }
      const selection = await confirmOnlineModels(preview.updates, preview.failed);
      if (!selection || !current(requestGeneration) || onlineJob?.state === 'running') return;
      starting = true;
      const data = await request('models/online', { url: ONLINE_MODEL_DIRECTORY, selection });
      if (!current(requestGeneration)) return;
      if (data.compatibility && showVersionNotice(data.compatibility)) return;
      if (!data.job || data.job.state !== 'running' || !Array.isArray(data.job.items)) {
        throw new Error('服务返回的更新状态不完整');
      }
      renderOnline(data.job);
    } catch (error) {
      if (current(requestGeneration)) toast(!starting ? `模型版本检查失败：${error.message}` : error.status
        ? `无法启动在线更新：${error.message}` : `更新请求的结果未知，正在检查状态：${error.message}`, true);
    } finally {
      onlineStarting = false;
      if (active) { updateControls(); scheduleOnlinePoll(0); }
    }
  });
  return {
    setActive(value) {
      if (active === value) return;
      active = value;
      generation++;
      if (active) {
        if (!operation) refresh(); else updateControls();
        scheduleOnlinePoll(0);
      } else {
        selectionSlot = '';
        element('location').close();
        element('device-picker').close();
        readSequence++;
        onlineSequence++;
        clearTimeout(onlineTimer);
        loading = false;
      }
    },
  };
}
