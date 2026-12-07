import { getLanguage, setLocalizedText } from '../../../webpadd/web/language.js';
import './software-update-progress.css';

const steps = [
  ['prepare', '检查发布包', '正在验证发布签名与设备版本'],
  ['download', '下载安装包', '正在下载运行包'],
  ['verify', '校验安装包', '正在校验运行包'],
  ['checkpoint', '保存回退文件', '正在保存更新前的软件'],
  ['fetch', '获取源码', '正在获取发布源码'],
  ['rest', '机器人休息', '正在等待机器人休息并锁定控制'],
  ['install', '安装软件', '正在安装软件'],
  ['restart', '重启与验收', '正在重启并检查服务'],
];

const activities = {
  preflight: '检查工作区和安装权限',
  manifest: '读取发布清单并核对签名',
  download: '下载构建包',
  verify: '校验构建包 SHA-256',
  checkpoint: '保存现有软件以备回退',
  fetch_branch: '获取发布分支',
  fetch_tag: '获取发布标签并核对源码版本',
  recovery: '准备更新中断后的恢复程序',
  rest: '等待机器人休息并锁定控制',
  stop: '停止机器人服务',
  switch_source: '切换 WonderDuck 与 Studio 源码',
  install_bundle: '解压、安装并校验运行组件',
  start: '启动机器人服务',
  health: '检查机器人、Studio 和网页操控服务',
  offline_verify: '正在校验离线更新包',
  offline_source: '正在导入离线源码',
  restore: '正在恢复备份的软件',
  rollback: '恢复更新前的文件',
  rollback_start: '启动并检查恢复后的服务',
  done: '新版服务检查通过',
};

function duration(seconds) {
  const total = Math.max(0, Math.floor(seconds));
  const minutes = Math.floor(total / 60);
  const pad = value => String(value).padStart(2, '0');
  const elapsed = pad(minutes % 60) + ':' + pad(total % 60);
  return minutes < 60 ? elapsed : pad(Math.floor(minutes / 60)) + ':' + elapsed;
}

export function createSoftwareUpdateProgress($) {
  const dialog = $('software-update-progress');
  const close = $('software-update-close');
  const retry = $('software-update-retry');
  const stage = $('software-update-stage');
  const stepList = $('software-update-steps');
  const log = $('software-update-log');
  const connection = $('software-update-connection');
  const progress = $('software-update-download');
  const transfer = $('software-update-transfer');
  const error = $('software-update-error');
  let phase, stageStarted, started, timer, lastStep, shownActivities, stageElapsed;
  let reloadOnClose = false, restoring = false;
  let onContinue;

  for (const [, label] of steps) {
    const item = document.createElement('li');
    setLocalizedText(item, label);
    stepList.append(item);
  }
  dialog.addEventListener('cancel', event => {
    if (close.disabled) event.preventDefault();
  });
  dialog.addEventListener('close', () => {
    if (reloadOnClose) window.location.reload();
  });
  retry.addEventListener('click', () => {
    const action = onContinue;
    dialog.close();
    action?.();
  });

  function updateTime(now = performance.now()) {
    $('software-update-elapsed').textContent = duration((now - started) / 1000);
    $('software-update-stage-elapsed').textContent = duration(stageElapsed ?? ((now - stageStarted) / 1000));
  }

  function show(job, observed) {
    const now = performance.now();
    const done = job.phase === 'done';
    const failed = job.phase === 'failed';
    const finished = done || failed;
    const reported = finished ? job.updated_monotonic : observed;
    if (Number.isFinite(reported) && Number.isFinite(job.started_monotonic) && job.started_monotonic <= reported) {
      started = Math.min(started, now - (reported - job.started_monotonic) * 1000);
    }
    if (job.phase !== phase) {
      phase = job.phase;
      if (!finished) stageStarted = now;
    }
    if (Number.isFinite(reported) && Number.isFinite(job.phase_started_monotonic) && job.phase_started_monotonic <= reported) {
      if (!finished) stageStarted = now - (reported - job.phase_started_monotonic) * 1000;
      else stageElapsed = reported - job.phase_started_monotonic;
    }
    if (finished && stageElapsed === undefined) stageElapsed = (now - stageStarted) / 1000;
    updateTime(now);

    const activePhase = failed || job.phase === 'rollback' ? job.failed_phase : job.phase;
    const index = steps.findIndex(([name]) => name === (activePhase === 'restore' ? 'install' : activePhase));
    if (index >= 0) lastStep = index;
    for (const [i, item] of Array.from(stepList.children).entries()) {
      item.hidden = (job.offline === true && steps[i][0] === 'download')
        || (restoring && ['download', 'verify', 'fetch'].includes(steps[i][0]));
      item.dataset.state = done || i < lastStep ? 'done' : i === lastStep ? (failed ? 'failed' : 'current') : 'pending';
      if (item.dataset.state === 'current') item.setAttribute('aria-current', 'step');
      else item.removeAttribute('aria-current');
    }
    const message = failed && restoring
      ? (job.rollback === 'done' || job.rollback === 'unneeded' ? '版本回退失败，设备仍运行回退前的软件' : '版本回退失败')
      : failed ? ({
      done: '更新失败，已恢复更新前的软件',
      failed: '更新失败，自动恢复未完成',
      unneeded: '更新失败，设备仍运行原版本',
    })[job.rollback] || '无法确认更新结果' : done ? (restoring ? '版本回退完成' : '软件更新完成')
      : job.phase === 'rollback' ? '正在恢复更新前的软件'
      : job.phase === 'restore' ? '正在恢复备份的软件'
      : job.phase === 'download' && job.retry_attempt > 1 ? '正在重试下载'
      : steps[index]?.[2] || '正在准备软件更新';
    if (stage.dataset.message !== message) {
      stage.dataset.message = message;
      setLocalizedText(stage, message);
    }
    error.hidden = !failed;
    if (failed) setLocalizedText(error, [job.error, job.rollback_error].filter(Boolean).join(' / '));
    transfer.hidden = job.phase !== 'download';
    if (Number.isFinite(job.progress)) progress.value = job.progress;
    else progress.removeAttribute('value');
    const received = job.bytes_received ?? job.received_bytes;
    const total = job.bytes_total ?? job.total_bytes;
    const speed = job.speed_bps ?? job.bytes_per_second;
    const hasSize = Number.isFinite(total) && total > 0 && Number.isFinite(received) && received >= 0;
    const source = job.source === 'gitee' ? 'Gitee' : job.source === 'github' ? 'GitHub'
      : job.source === 'internal' ? '内网' : '';
    const size = $('software-update-size');
    const percent = $('software-update-percent');
    size.hidden = !hasSize;
    percent.textContent = progress.hasAttribute('value') ? `${Math.floor(progress.value)}%` : '';
    if (hasSize) {
      const number = new Intl.NumberFormat(getLanguage() === 'en' ? 'en' : 'zh-CN', { maximumFractionDigits: 1 });
      const mib = value => number.format(value / (1024 * 1024));
      size.textContent = `${mib(received)} / ${mib(total)} MiB`;
    }
    $('software-update-transfer-details').hidden = !source && !hasSize;
    $('software-update-source-detail').hidden = !source;
    setLocalizedText($('software-update-source'), source);
    $('software-update-speed-detail').hidden = !hasSize;
    $('software-update-eta-detail').hidden = !hasSize;
    const sampleAge = observed - job.updated_monotonic;
    const rate = $('software-update-speed');
    rate.textContent = '—';
    if (Number.isFinite(speed) && speed >= 0 && !(sampleAge > 5)) {
      const mib = 1024 * 1024;
      rate.textContent = speed >= mib ? `${(speed / mib).toFixed(1)} MiB/s`
        : speed >= 1024 ? `${(speed / 1024).toFixed(1)} KiB/s` : `${Math.round(speed)} B/s`;
    }
    const eta = job.remaining_seconds;
    $('software-update-eta').textContent = Number.isFinite(eta) && eta >= 0 ? duration(eta) : '—';
    const entries = job.activities?.filter(key => Object.hasOwn(activities, key)) || [];
    const activityKey = entries.join();
    if (entries.length && shownActivities !== activityKey) {
      const scrollTop = log.scrollTop;
      const atLatest = log.scrollHeight - scrollTop - log.clientHeight < 8;
      log.replaceChildren(...entries.map(key => {
        const item = document.createElement('li');
        setLocalizedText(item, activities[key]);
        return item;
      }));
      shownActivities = activityKey;
      $('software-update-activity').hidden = false;
      log.scrollTop = atLatest ? log.scrollHeight : scrollTop;
    }
    $('software-update-activity').hidden = !log.childElementCount;
    if (finished) clearInterval(timer);
    if (done) reloadOnClose = true;
  }

  return {
    get open() { return dialog.open; },
    start(startedAt = Date.now(), offline = false, restore = false) {
      restoring = restore;
      setLocalizedText($('software-update-title'), restoring ? '版本回退' : '软件更新');
      started = performance.now() - Math.max(0, Date.now() - startedAt);
      stageStarted = performance.now();
      stageElapsed = phase = shownActivities = undefined;
      lastStep = 0;
      reloadOnClose = false;
      onContinue = null;
      retry.hidden = true;
      log.replaceChildren();
      connection.hidden = true;
      close.disabled = true;
      show({phase: 'queued', offline});
      dialog.showModal();
      timer = setInterval(updateTime, 1000);
    },
    show,
    allowContinue(action) {
      onContinue = action;
      retry.hidden = false;
    },
    setConnected(connected) { connection.hidden = connected; },
    finish() {
      clearInterval(timer);
      close.disabled = false;
    },
  };
}
