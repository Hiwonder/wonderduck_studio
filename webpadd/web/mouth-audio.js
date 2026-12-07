const picker = document.querySelector('.mouth-audio-picker');
const pickerButton = document.querySelector('#mouth-audio-track');
const selectedName = document.querySelector('#mouth-audio-name');
const options = document.querySelector('#mouth-audio-options');
const random = document.querySelector('#mouth-audio-random');
const custom = document.querySelector('#mouth-audio-custom');
const fileInput = document.querySelector('#mouth-audio-file');
const status = document.querySelector('#mouth-audio-status');
let playlist;
let busy = false;

function render() {
  if (playlist) {
    const selected = playlist.tracks.find(track => track.id === playlist.settings.selected);
    selectedName.toggleAttribute('data-i18n-skip', Boolean(selected));
    selectedName.textContent = selected?.name ?? '嘴部音频';
    pickerButton.title = selected?.name ?? '';
    random.checked = playlist.settings.random;
  }
  updateAvailability();
}

function updateAvailability() {
  pickerButton.disabled = random.disabled = busy || !playlist?.tracks.length;
  custom.disabled = busy;
}

async function update(path, options, pending) {
  if (busy) return;
  busy = true;
  status.textContent = pending ?? '';
  status.hidden = !pending;
  updateAvailability();
  try {
    const response = await fetch(path, { cache: 'no-store', ...options });
    if (!response.ok) throw new Error(await response.text());
    playlist = await response.json();
    status.hidden = true;
  } catch (error) {
    status.textContent = error.message || '嘴部音频操作失败';
    status.hidden = false;
  } finally {
    busy = false;
    render();
  }
}

function save(selected) {
  return update('/mouth-audio', {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ selected, random: random.checked }),
  });
}

function closeOptions() {
  options.hidden = true;
  pickerButton.setAttribute('aria-expanded', 'false');
}

function openOptions() {
  const { top, bottom } = pickerButton.getBoundingClientRect();
  const panel = picker.closest('.control-panel').getBoundingClientRect();
  const roomAbove = top - Math.max(panel.top, 0);
  const roomBelow = Math.min(panel.bottom, window.innerHeight) - bottom;
  const openUp = roomBelow < 224 && roomAbove > roomBelow;
  picker.toggleAttribute('data-open-up', openUp);
  options.style.maxHeight = `${Math.max(40, Math.min(220, (openUp ? roomAbove : roomBelow) - 4))}px`;
  options.replaceChildren(...playlist.tracks.map(track => {
    const option = document.createElement('button');
    option.type = 'button';
    option.setAttribute('role', 'option');
    option.setAttribute('aria-selected', String(track.id === playlist.settings.selected));
    option.setAttribute('data-i18n-skip', '');
    option.textContent = track.name;
    option.title = track.name;
    option.addEventListener('click', async () => {
      closeOptions();
      if (track.id !== playlist.settings.selected) await save(track.id);
      if (document.activeElement === document.body) pickerButton.focus({ preventScroll: true });
    });
    return option;
  }));
  options.hidden = false;
  pickerButton.setAttribute('aria-expanded', 'true');
  const selected = options.querySelector('[aria-selected="true"]');
  if (selected) options.scrollTop = selected.offsetTop;
}

pickerButton.addEventListener('click', () => options.hidden ? openOptions() : closeOptions());
picker.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !options.hidden) {
    event.preventDefault();
    closeOptions();
    pickerButton.focus({ preventScroll: true });
    return;
  }
  if (!['ArrowDown', 'ArrowUp', 'Home', 'End'].includes(event.key)) return;
  if (options.hidden && !['ArrowDown', 'ArrowUp'].includes(event.key)) return;
  event.preventDefault();
  if (options.hidden) openOptions();
  const choices = [...options.querySelectorAll('[role="option"]')];
  const current = choices.indexOf(document.activeElement);
  if (event.key === 'Home') choices[0]?.focus();
  else if (event.key === 'End') choices.at(-1)?.focus();
  else if (current === -1) options.querySelector('[aria-selected="true"]')?.focus();
  else choices[(current + (event.key === 'ArrowDown' ? 1 : -1) + choices.length) % choices.length].focus();
});
for (const eventType of ['pointerdown', 'focusin']) {
  document.addEventListener(eventType, event => {
    if (!options.hidden && !picker.contains(event.target)) closeOptions();
  });
}
random.addEventListener('change', () => save(playlist.settings.selected));
custom.addEventListener('click', () => fileInput.click());
fileInput.addEventListener('change', () => {
  const file = fileInput.files[0];
  fileInput.value = '';
  if (!file) return;
  update('/mouth-audio/import', {
    method: 'POST',
    headers: { 'Content-Type': 'application/octet-stream' },
    body: new Blob([JSON.stringify({ name: file.name }), '\n', file]),
  }, '正在导入音频');
});
update('/mouth-audio');
