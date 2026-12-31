// Dashboard logic. All server-provided strings (chapter titles, file names) are
// inserted with textContent, never innerHTML, because EPUB content is untrusted.
(function () {
  const { api, toast } = window.Storytime;
  const $ = (id) => document.getElementById(id);
  const FOLDER_RE = /^[A-Za-z0-9_][A-Za-z0-9 _.\-]{0,63}$/;
  const ACTIVE = ['queued', 'loading', 'running', 'paused'];

  const state = {
    config: null,
    book: null,           // { id, title, filename, chapters }
    selected: new Set(),
    job: null,
    previewIndex: null,
    lastStatus: null,
    openFolder: null,
    playing: null,
  };

  function el(tag, props = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(props)) {
      if (k === 'class') node.className = v;
      else if (k === 'text') node.textContent = v;
      else if (k.startsWith('on')) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v);
    }
    for (const c of [].concat(children)) if (c) node.append(c);
    return node;
  }

  const fmtTime = (s) => {
    if (s == null || !isFinite(s)) return '…';
    s = Math.max(0, Math.round(s));
    const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), sec = s % 60;
    return h ? `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}` : `${m}:${String(sec).padStart(2, '0')}`;
  };

  const CHEVRON = '<svg class="chev" viewBox="0 0 12 8" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m1 1.5 5 5 5-5"/></svg>';
  const CHECK = '<svg class="check-mark" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m3 8.5 3.2 3L13 4.5"/></svg>';
  const ICONS = {
    folder: '<path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/>',
    headphones: '<path d="M4 15v-3a8 8 0 0 1 16 0v3"/><rect x="3" y="14" width="4" height="6" rx="1.5"/><rect x="17" y="14" width="4" height="6" rx="1.5"/>',
    file: '<path d="M6 3h8l4 4v14H6z"/><path d="M14 3v4h4"/>',
  };
  function emptyState(icon, title, text) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.6');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.innerHTML = ICONS[icon]; // static markup defined above, no user data
    const plate = el('div', { class: 'icon-plate', 'aria-hidden': 'true' });
    plate.append(svg);
    return el('div', { class: 'empty-state' }, [plate, el('div', { class: 'title-sm', text: title }), el('p', { text })]);
  }

  // Accessible single-select with a description under every option.
  // Creates a hidden input with id=name so the rest of the code can read .value.
  function createSelect(root, name, options, value) {
    const input = el('input', { type: 'hidden', id: name });
    const labelId = root.dataset.label;
    const btn = el('button', { type: 'button', class: 'select-btn', role: 'combobox', 'aria-haspopup': 'listbox', 'aria-expanded': 'false', 'aria-labelledby': labelId });
    const list = el('ul', { class: 'select-list', role: 'listbox', tabindex: '-1', 'aria-labelledby': labelId });
    list.hidden = true;
    let current = 0;
    let active = 0;
    const optionEls = options.map((o, i) => {
      const li = el('li', { class: 'select-opt', role: 'option', id: `${name}-opt-${i}`, 'aria-selected': 'false' });
      li.append(el('span', { class: 'select-text' }, [el('span', { class: 'opt-label', text: o.label }), el('span', { class: 'opt-desc', text: o.desc })]));
      li.insertAdjacentHTML('beforeend', CHECK);
      li.addEventListener('mousedown', (e) => e.preventDefault()); // keep focus on the button
      li.addEventListener('click', () => { choose(i); close(); btn.focus(); });
      li.addEventListener('mousemove', () => setActive(i));
      list.append(li);
      return li;
    });
    function paintButton() {
      const o = options[current];
      btn.replaceChildren(el('span', { class: 'select-text' }, [el('span', { class: 'opt-label', text: o.label }), el('span', { class: 'opt-desc', text: o.desc })]));
      btn.insertAdjacentHTML('beforeend', CHEVRON);
    }
    function choose(i, silent) {
      current = i;
      input.value = options[i].value;
      optionEls.forEach((li, k) => li.setAttribute('aria-selected', String(k === i)));
      paintButton();
      if (!silent) input.dispatchEvent(new Event('input', { bubbles: true }));
    }
    function setActive(i) {
      active = (i + options.length) % options.length;
      optionEls.forEach((li, k) => li.classList.toggle('active', k === active));
      btn.setAttribute('aria-activedescendant', optionEls[active].id);
      optionEls[active].scrollIntoView({ block: 'nearest' });
    }
    function open() {
      document.dispatchEvent(new CustomEvent('select:open', { detail: root }));
      list.hidden = false; root.classList.add('open'); btn.setAttribute('aria-expanded', 'true'); setActive(current);
    }
    function close() {
      list.hidden = true; root.classList.remove('open'); btn.setAttribute('aria-expanded', 'false'); btn.removeAttribute('aria-activedescendant');
    }
    btn.addEventListener('click', () => (list.hidden ? open() : close()));
    btn.addEventListener('keydown', (e) => {
      const isOpen = !list.hidden;
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        e.preventDefault();
        if (!isOpen) open(); else setActive(active + (e.key === 'ArrowDown' ? 1 : -1));
      } else if (e.key === 'Home' && isOpen) { e.preventDefault(); setActive(0); }
      else if (e.key === 'End' && isOpen) { e.preventDefault(); setActive(options.length - 1); }
      else if ((e.key === 'Enter' || e.key === ' ') && isOpen) { e.preventDefault(); choose(active); close(); }
      else if (e.key === 'Escape' && isOpen) { e.preventDefault(); close(); }
      else if (e.key === 'Tab' && isOpen) close();
    });
    document.addEventListener('click', (e) => { if (!root.contains(e.target)) close(); });
    document.addEventListener('select:open', (e) => { if (e.detail !== root) close(); });
    root.replaceChildren(input, btn, list);
    choose(Math.max(0, options.findIndex((o) => o.value === value)), true);
  }

  const VOICE_OPTIONS = [
    { value: 'female', label: 'Female blend', desc: 'Warm and clear. Heart, Bella and Sarah mixed together.' },
    { value: 'male', label: 'Male blend', desc: 'Steady and calm. Michael, Fenrir and Puck mixed together.' },
    { value: 'custom', label: 'Custom blend', desc: 'Mix your own narrator from the available voices.' },
  ];
  const FILLER_OPTIONS = {
    off: ['Off', 'Reads the text exactly as written.'],
    light: ['Light', 'An occasional "um" or "hmm".'],
    medium: ['Medium', 'Sounds like someone thinking aloud.'],
    heavy: ['Heavy', 'Very conversational. Best for fun.'],
  };

  const fmtLong = (s) => {
    const h = Math.floor(s / 3600), m = Math.round((s % 3600) / 60);
    return h ? `${h}h ${m}m` : `${Math.max(1, m)} min`;
  };
  const jobActive = () => state.job && ACTIVE.includes(state.job.status);

  // ---------- Demo mode (no backend, e.g. GitHub Pages) ----------
  const DEMO_BOOK = {
    id: 'demo', title: 'The Little Lamp (sample book)', filename: 'sample-book.epub',
    texts: [
      ['The Lamp on the Hill', 'At the top of a quiet hill stood a little lamp. Every evening, when the sky turned the colour of peaches, it flickered awake and looked out over the sleeping town.\n\nNobody remembered who had put it there. Everyone was glad that it was.'],
      ['The Traveller', 'One night a traveller climbed the hill. She was tired, and her boots were wet from the long road. The lamp gave off a warm yellow glow, and she sat beneath it to rest.\n\n"Thank you," she said softly. The lamp did not answer, but it burned a little brighter.'],
      ['A Story for the Road', 'The traveller opened her bag and took out a small book. She began to read aloud, and the words drifted down the hill like leaves on a stream.\n\nThe lamp listened to every one.'],
      ['Morning', 'When the sun came up, the lamp grew pale and the traveller stood to go. She tucked the book away and smiled at the hill, the town and the little lamp.\n\n"I will come back," she said.'],
      ['The Lamp Waits', 'The lamp waited through winter and spring. Each evening it woke, and each evening it looked down the road.\n\nAnd one evening, far away, a small light began to climb the hill.'],
    ],
  };
  DEMO_BOOK.chapters = DEMO_BOOK.texts.map(([title, text], index) => {
    const words = text.split(/\s+/).length;
    return { index, title, text, words, minutes: Math.max(1, Math.round(words / 150)), chunks: 1 };
  });
  const DEMO_CONFIG = {
    output_root: 'demo (no output directory)',
    models: [{ id: 'kokoro-82m', label: 'Kokoro 82M', detail: 'Natural, fast narration. Runs on a GPU or CPU.' }],
    voices: ['af_alloy', 'af_aoede', 'af_bella', 'af_heart', 'af_jessica', 'af_kore', 'af_nicole', 'af_nova', 'af_river', 'af_sarah', 'af_sky', 'am_adam', 'am_echo', 'am_eric', 'am_fenrir', 'am_liam', 'am_michael', 'am_onyx', 'am_puck', 'am_santa'],
    disfluency: ['off', 'light', 'medium', 'heavy'],
  };

  // Tell the visitor why nothing happens, and point to the setup steps.
  function demoNotice() {
    toast('This is a preview with no backend. Follow the setup steps at the top to make real audio.', true);
    const banner = $('demoBanner');
    banner.scrollIntoView({ behavior: 'smooth', block: 'start' });
    banner.classList.remove('flash');
    void banner.offsetWidth; // restart the animation
    banner.classList.add('flash');
  }

  function enterDemo() {
    state.demo = true;
    document.body.classList.add('is-demo');
    $('demoBanner').hidden = false;
    $('deviceBadge').textContent = 'Demo mode';
    $('deviceBadge').title = 'This page has no backend';
    $('pathChip').title = 'There is no output directory in demo mode';
    $('demoBook').hidden = false;
    $('chooseFile').textContent = 'Choose file';
    document.querySelector('.sys-head').hidden = true;
    $('sys').hidden = true;
    state.folders = [];
    setupForm(DEMO_CONFIG);
    $('folderPrefix').textContent = '~/audiobooks/';
    loadFolders();
    renderJob();
    $('statusText').textContent = 'Demo';
    document.querySelectorAll('.copy').forEach((btn) => btn.addEventListener('click', async () => {
      const text = btn.parentElement.querySelector('pre').textContent;
      try {
        await navigator.clipboard.writeText(text);
        btn.textContent = 'Copied';
      } catch (_) {
        const range = document.createRange();
        range.selectNodeContents(btn.parentElement.querySelector('pre'));
        getSelection().removeAllRanges(); getSelection().addRange(range);
        btn.textContent = 'Press Ctrl+C';
      }
      setTimeout(() => { btn.textContent = 'Copy'; }, 1800);
    }));
  }

  // ---------- Init ----------
  function setupForm(c) {
    $('outputRoot').textContent = c.output_root;
    const root = c.output_root.replace(/\/$/, '') + '/';
    $('folderPrefix').textContent = root.length > 28 ? '…' + root.slice(-27) : root;
    $('folderPrefix').title = root;
    const sel = (name) => document.querySelector(`.select[data-name="${name}"]`);
    createSelect(sel('model'), 'model', c.models.map((m) => ({ value: m.id, label: m.label, desc: m.detail })), c.models[0].id);
    createSelect(sel('voiceType'), 'voiceType', VOICE_OPTIONS, 'female');
    createSelect(sel('disfluency'), 'disfluency', c.disfluency.map((d) => ({ value: d, label: (FILLER_OPTIONS[d] || [d])[0], desc: (FILLER_OPTIONS[d] || ['', ''])[1] })), 'off');
    $('voiceType').addEventListener('input', validate);
    $('voiceList').textContent = 'Available: ' + c.voices.join(', ') + '. Weights are optional.';
  }

  async function init() {
    const isLocal = ['localhost', '127.0.0.1', '[::1]', '::1'].includes(location.hostname);
    const forceDemo = new URLSearchParams(location.search).get('demo') === '1';
    if (!forceDemo) {
      try {
        state.config = await api('config');
      } catch (e) {
        if (isLocal) { toast('Cannot reach the Storytime server: ' + e.message, true); return; }
      }
    }
    // No backend answered (hosted site, file:// or ?demo=1): show the preview.
    if (!state.config) { enterDemo(); return; }
    const c = state.config;
    setupForm(c);
    renderSystem(c.system);
    // Restore the last uploaded book and any running job after a page refresh.
    try {
      const { books } = await api('books');
      if (books.length) setBook(books[books.length - 1]);
    } catch (_) { /* ignore */ }
    await loadFolders();
    poll();
  }
  // ---------- Upload ----------
  async function upload(file) {
    if (!file) return;
    if (state.demo) { demoNotice(); return; }
    if (!/\.(epub|md)$/i.test(file.name)) { toast('Only .epub and .md files are supported.', true); return; }
    const btn = $('chooseFile');
    btn.disabled = true; btn.textContent = 'Reading book…';
    try {
      const book = await api('upload', { method: 'POST', headers: { 'X-Filename': encodeURIComponent(file.name) }, body: file });
      setBook(book);
      toast(`Found ${book.chapters.length} chapters.`);
    } catch (e) {
      toast(e.message, true);
    } finally {
      btn.disabled = false; btn.textContent = 'Choose file';
      $('fileInput').value = '';
    }
  }

  function setBook(book) {
    state.book = book;
    state.selected = new Set(book.chapters.filter((c) => c.words > 0).map((c) => c.index));
    state.previewIndex = null;
    $('preview').hidden = true;
    $('dropzone').hidden = true;
    $('bookLine').hidden = false;
    $('chaptersCard').hidden = false;
    $('settingsCard').hidden = false;
    $('bookTitle').textContent = book.title;
    $('bookFile').textContent = book.filename;
    $('bookFile').title = book.filename;
    const words = book.chapters.reduce((n, c) => n + c.words, 0);
    $('bookChips').replaceChildren(
      el('span', { class: 'chip', text: `${book.chapters.length} chapters` }),
      el('span', { class: 'chip', text: `${words.toLocaleString()} words` }),
      el('span', { class: 'chip', text: `About ${fmtLong(words / 150 * 60)} of audio` }),
    );
    if (!$('folder').value) $('folder').value = slug(book.title);
    renderChapters();
    validate();
  }

  const slug = (t) => t.toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 48) || 'audiobook';

  // ---------- Chapters ----------
  function renderChapters() {
    const list = $('chapterList');
    list.replaceChildren();
    const jobChapters = jobForBook() ? new Map(state.job.chapters.map((c) => [c.index, c])) : new Map();
    for (const c of state.book.chapters) {
      const jc = jobChapters.get(c.index);
      const cb = el('input', { type: 'checkbox', 'aria-label': `Select ${c.title}` });
      cb.checked = state.selected.has(c.index);
      cb.disabled = c.words === 0;
      cb.addEventListener('change', () => {
        cb.checked ? state.selected.add(c.index) : state.selected.delete(c.index);
        updateCount(); validate();
      });
      const name = el('span', { class: 'name', title: c.title, text: `${c.index}. ${c.title}`, tabindex: '0', role: 'button' });
      name.addEventListener('click', () => preview(c.index));
      name.addEventListener('keydown', (e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); preview(c.index); } });
      const meta = el('span', { class: 'meta', text: c.words ? `${c.words.toLocaleString()} words · ~${c.minutes} min` : 'no text' });
      const status = el('span', { class: 'status-pill' + (jc ? ' ' + jc.status : ''), text: jc ? jc.status : '' });
      if (!jc || jc.status === 'pending') status.hidden = true;
      const bar = el('span', { class: 'bar' }, el('span'));
      if (jc && jc.chunks_total) bar.firstChild.style.width = Math.round(jc.chunks_done / jc.chunks_total * 100) + '%';
      const row = el('li', { class: 'chapter' + (c.words === 0 ? ' empty' : '') + (state.previewIndex === c.index ? ' active' : ''), 'data-index': c.index }, [cb, name, meta, status, bar]);
      list.append(row);
    }
    updateCount();
  }

  // Only update the status pills and bars, so scroll position and focus survive polling.
  function updateChapterStatuses() {
    if (!state.book) return;
    const jc = jobForBook() ? new Map(state.job.chapters.map((c) => [c.index, c])) : new Map();
    for (const row of $('chapterList').children) {
      const c = jc.get(Number(row.dataset.index));
      const pill = row.querySelector('.status-pill');
      const bar = row.querySelector('.bar > span');
      if (!c || c.status === 'pending') {
        pill.hidden = true; bar.style.width = '0';
      } else {
        pill.hidden = false; pill.textContent = c.status; pill.className = 'status-pill ' + c.status;
        bar.style.width = (c.status === 'done' ? 100 : c.chunks_total ? Math.round(c.chunks_done / c.chunks_total * 100) : 0) + '%';
      }
    }
  }

  const jobForBook = () => (state.job && state.book && state.job.book_id === state.book.id ? state.job : null);

  function updateCount() {
    const chosen = state.book.chapters.filter((c) => state.selected.has(c.index));
    const mins = chosen.reduce((n, c) => n + c.minutes, 0);
    $('selCount').textContent = `${chosen.length} of ${state.book.chapters.length} selected · ~${mins} min of audio`;
  }

  function setSelection(predicate) {
    state.selected = new Set(state.book.chapters.filter((c) => c.words > 0 && predicate(c)).map((c) => c.index));
    for (const row of $('chapterList').children) {
      row.querySelector('input').checked = state.selected.has(Number(row.dataset.index));
    }
    updateCount(); validate();
  }

  async function preview(index) {
    state.previewIndex = index;
    for (const row of $('chapterList').children) row.classList.toggle('active', Number(row.dataset.index) === index);
    const c = state.book.chapters[index];
    $('preview').hidden = false;
    $('previewTitle').textContent = c.title;
    $('previewText').textContent = 'Loading…';
    if (state.demo) { $('previewText').textContent = c.text; $('previewText').scrollTop = 0; return; }
    try {
      const data = await api(`books/${state.book.id}/chapters/${index}`);
      if (state.previewIndex !== index) return;
      $('previewText').textContent = data.text || 'This chapter has no readable text.';
      $('previewText').scrollTop = 0;
    } catch (e) {
      $('previewText').textContent = e.message;
    }
  }

  // ---------- Settings / validation ----------
  function folderState() {
    const v = $('folder').value.trim();
    if (!v) return { ok: false, msg: '' };
    if (!FOLDER_RE.test(v) || v === '.' || v === '..') return { ok: false, msg: 'Use letters, numbers, spaces, dot, dash or underscore (max 64).' };
    return { ok: true, msg: '' };
  }

  function validate() {
    const f = folderState();
    const input = $('folder');
    input.setAttribute('aria-invalid', String(!f.ok && !!input.value.trim()));
    const exists = (state.folders || []).find((x) => x.name === input.value.trim());
    $('folderHint').textContent = f.msg || (exists ? `Existing folder with ${exists.files} file(s). New files are added to it.` : 'Created inside the output directory. Existing folders are reused.');
    $('customVoiceField').hidden = $('voiceType').value !== 'custom';
    const ready = state.book && state.selected.size > 0 && f.ok && !jobActive()
      && ($('voiceType').value !== 'custom' || $('voices').value.trim());
    $('btnStart').disabled = !ready;
  }

  // ---------- Job control ----------
  async function start() {
    if (state.demo) { demoNotice(); return; }
    $('btnStart').disabled = true;
    try {
      const job = await api('jobs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          book_id: state.book.id,
          chapters: [...state.selected],
          folder: $('folder').value.trim(),
          model: $('model').value,
          voice_type: $('voiceType').value,
          voices: $('voices').value.trim(),
          disfluency: $('disfluency').value,
          skip_existing: $('skipExisting').checked,
        }),
      });
      state.job = job;
      renderJob();
      renderChapters();
      poll(true);
    } catch (e) {
      toast(e.message, true);
      validate();
    }
  }

  async function control(action) {
    try {
      state.job = await api(`jobs/current/${action}`, { method: 'POST' });
      renderJob();
    } catch (e) { toast(e.message, true); }
  }

  let pollTimer;
  async function poll(immediate) {
    clearTimeout(pollTimer);
    try {
      const data = await api('jobs/current');
      const hadJob = !!state.job;
      state.job = data.job;
      renderSystem(data.system);
      if (state.job && !hadJob) renderChapters();
      renderJob();
    } catch (e) {
      $('statusText').textContent = 'Server offline';
    }
    pollTimer = setTimeout(poll, jobActive() ? 1000 : 4000);
  }

  function renderJob() {
    const j = state.job;
    const status = j ? j.status : 'idle';
    const label = { idle: 'Idle', queued: 'Queued', loading: 'Loading model', running: 'Generating', paused: 'Paused', done: 'Complete', cancelled: 'Cancelled', error: 'Error' }[status];
    $('statusText').textContent = label;
    const badge = $('statusBadge');
    badge.className = 'badge' + (status === 'done' ? ' ok' : status === 'error' ? ' err' : '') + (status === 'running' || status === 'loading' ? ' live' : '');

    const total = j ? j.chunks_total : 0;
    const done = j ? j.chunks_done : 0;
    const pct = status === 'done' ? 100 : total ? Math.min(99, Math.floor(done / total * 100)) : 0;
    $('pct').textContent = pct + '%';
    const bar = $('progress');
    bar.firstChild.style.width = pct + '%';
    bar.setAttribute('aria-valuenow', String(pct));
    bar.classList.toggle('paused', status === 'paused');

    const chapters = j ? j.chapters.filter((c) => c.status !== 'skipped') : [];
    const finished = chapters.filter((c) => c.status === 'done' || c.status === 'error').length;
    $('statChapters').textContent = `${finished} / ${chapters.length}`;
    $('statElapsed').textContent = fmtTime(j ? j.elapsed_seconds : 0);
    $('statEta').textContent = status === 'done' ? 'Done' : j && j.eta_seconds != null ? fmtTime(j.eta_seconds) : '…';
    const skipped = j ? j.chapters.length - chapters.length : 0;
    $('progressCaption').textContent = !j ? 'No job yet.'
      : status === 'paused' ? 'Paused. Resume to continue from the current sentence.'
      : status === 'loading' ? 'Loading the voice model. The first run can take a minute.'
      : `${done.toLocaleString()} of ${total.toLocaleString()} text chunks${skipped ? ` · ${skipped} skipped` : ''}`;

    $("jobMeta").textContent = j ? `Saving to ${j.folder}/ · ${j.voice}` : "";
    const err = $('jobError');
    const failed = j ? j.chapters.filter((c) => c.status === 'error') : [];
    err.hidden = !(j && (j.message || failed.length));
    if (!err.hidden) err.textContent = j.message || `${failed.length} chapter(s) failed: ${failed.map((c) => `${c.title} (${c.error})`).join('; ')}`;

    $('btnStart').hidden = jobActive();
    $('btnPause').hidden = status !== 'running';
    $('btnResume').hidden = status !== 'paused';
    $('btnCancel').hidden = !jobActive();

    renderLog(j ? j.log : []);

    updateChapterStatuses();
    validate();

    if (state.lastStatus && ACTIVE.includes(state.lastStatus) && !ACTIVE.includes(status)) {
      if (status === 'done') toast('Generation complete.');
      if (status === 'cancelled') toast('Generation cancelled.');
      loadFolders().then(() => { if (j && j.folder) openFolder(j.folder); });
    }
    state.lastStatus = status;
  }

  let renderedLogs = null;
  function renderLog(lines) {
    const log = $('log');
    const key = lines.length + (lines.length ? lines[lines.length - 1].t + lines[lines.length - 1].msg : '');
    if (key === renderedLogs) return;
    renderedLogs = key;
    const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 12;
    $('logCount').textContent = String(lines.length);
    $('lastEvent').textContent = lines.length ? lines[lines.length - 1].msg : 'Nothing yet.';
    if (!lines.length) {
      log.replaceChildren(el('li', { class: 'placeholder', text: 'Nothing yet. Events appear here once you press Generate.' }));
      return;
    }
    log.replaceChildren(...lines.map((l) => el('li', {}, [el('time', { text: l.t }), el('span', { text: l.msg })])));
    if (atBottom) log.scrollTop = log.scrollHeight;
  }

  function renderSystem(s) {
    if (!s) return;
    $('deviceBadge').textContent = s.model_loaded ? `Model loaded · ${s.device === 'cuda' ? 'GPU' : 'CPU'}` : 'Model not loaded';
    const meter = (k, pct, text) => el('div', { class: 'meter' }, [el('span', { text: k }), el('div', { class: 'track' }, el('span', { style: `width:${Math.min(100, pct)}%` })), el('span', { text })]);
    $('sys').replaceChildren(...[
      meter('RAM', s.ram_percent, `${s.ram_used_gb} / ${s.ram_total_gb} GB`),
      s.vram_total_gb != null ? meter('VRAM', s.vram_percent, `${s.vram_used_gb} / ${s.vram_total_gb} GB`) : null,
      meter('Disk', (1 - s.disk_free_gb / s.disk_total_gb) * 100, `${s.disk_free_gb} GB free`),
    ].filter(Boolean));
  }

  // ---------- Library ----------
  async function loadFolders() {
    if (state.demo) {
      $('folders').replaceChildren(emptyState('folder', 'No audiobooks in the demo', 'On your own computer, finished folders appear here.'));
      return;
    }
    try {
      const { folders } = await api('folders');
      state.folders = folders;
      $('folderList').replaceChildren(...folders.map((f) => el('option', { value: f.name })));
      const box = $('folders');
      box.replaceChildren();
      if (!folders.length) box.append(emptyState('folder', 'No audiobooks yet', 'Generate a chapter and its folder will appear here.'));
      for (const f of folders) {
        box.append(el('div', { class: 'folder-row' }, [
          el('div', {}, [el('div', { class: 'name', text: f.name }), el('div', { class: 'caption muted', text: `${f.files} file(s) · ${f.size_mb} MB` })]),
          el('button', { class: 'btn btn-outline btn-sm', type: 'button', text: 'Open', onclick: () => openFolder(f.name) }),
        ]));
      }
      validate();
    } catch (e) { toast(e.message, true); }
  }

  async function openFolder(name) {
    state.openFolder = name;
    $('filesTitle').textContent = `Chapters in ${name}`;
    const box = $('files');
    try {
      const { files } = await api('folders/' + encodeURIComponent(name));
      box.replaceChildren();
      if (!files.length) box.append(emptyState('file', 'This folder is empty', 'Chapters appear here as they finish.'));
      for (const f of files) {
        const row = el('div', { class: 'track-row' + (state.playing === f.url ? ' playing' : '') }, [
          el('span', { class: 'name', title: f.name, text: f.name }),
          el('span', { class: 'caption muted', text: `${f.size_mb} MB` }),
          el('span', {}, [
            el('button', { class: 'btn btn-outline btn-sm', type: 'button', text: 'Play', onclick: () => play(f) }),
            ' ',
            el('a', { class: 'btn btn-text btn-sm', href: f.url + '?download=1', text: 'Download' }),
          ]),
        ]);
        row.dataset.url = f.url;
        box.append(row);
      }
    } catch (e) { box.replaceChildren(emptyState('file', 'Could not open folder', e.message)); }
  }

  function play(f) {
    state.playing = f.url;
    $('player').hidden = false;
    $('nowPlaying').textContent = f.name;
    const audio = $('audio');
    audio.src = f.url;
    audio.play().catch(() => { /* user can press play */ });
    for (const r of $('files').children) r.classList.toggle('playing', r.dataset.url === f.url);
  }

  // ---------- Wiring ----------
  $('chooseFile').addEventListener('click', () => (state.demo ? demoNotice() : $('fileInput').click()));
  $('demoBook').addEventListener('click', () => setBook(DEMO_BOOK));
  $('fileInput').addEventListener('change', (e) => upload(e.target.files[0]));
  $('replaceBook').addEventListener('click', () => {
    if (jobActive()) { toast('Cancel the running job before replacing the book.', true); return; }
    $('dropzone').hidden = false; $('bookLine').hidden = true;
  });
  const dz = $('dropzone');
  ['dragenter', 'dragover'].forEach((t) => dz.addEventListener(t, (e) => { e.preventDefault(); dz.classList.add('over'); }));
  ['dragleave', 'drop'].forEach((t) => dz.addEventListener(t, (e) => { e.preventDefault(); dz.classList.remove('over'); }));
  dz.addEventListener('drop', (e) => upload(e.dataTransfer.files[0]));

  $('selAll').addEventListener('click', () => setSelection(() => true));
  $('selNone').addEventListener('click', () => setSelection(() => false));
  const rangePop = $('rangeForm');
  function toggleRange(open) {
    rangePop.hidden = !open;
    $('rangeBtn').setAttribute('aria-expanded', String(open));
    if (open) $('rangeFrom').focus();
  }
  $('rangeBtn').addEventListener('click', () => toggleRange(rangePop.hidden));
  document.addEventListener('click', (e) => { if (!rangePop.hidden && !e.target.closest('.pop-wrap')) toggleRange(false); });
  rangePop.addEventListener('keydown', (e) => { if (e.key === 'Escape') { toggleRange(false); $('rangeBtn').focus(); } });
  $('rangeForm').addEventListener('submit', (e) => {
    e.preventDefault();
    toggleRange(false);
    const a = $('rangeFrom').value === '' ? 0 : Number($('rangeFrom').value);
    const b = $('rangeTo').value === '' ? Infinity : Number($('rangeTo').value);
    setSelection((c) => c.index >= a && c.index <= b);
  });
  $('closePreview').addEventListener('click', () => { $('preview').hidden = true; state.previewIndex = null; renderChapterActive(); });
  const renderChapterActive = () => { for (const row of $('chapterList').children) row.classList.remove('active'); };

  for (const id of ['folder', 'voices']) $(id).addEventListener('input', validate);
  $('btnStart').addEventListener('click', start);
  $('btnPause').addEventListener('click', () => control('pause'));
  $('btnResume').addEventListener('click', () => control('resume'));
  $('btnCancel').addEventListener('click', () => { if (confirm('Cancel this job? Finished chapters are kept.')) control('cancel'); });
  const modal = $('activityModal');
  $('activityBtn').addEventListener('click', () => { modal.showModal(); $('log').scrollTop = $('log').scrollHeight; });
  $('closeActivity').addEventListener('click', () => modal.close());
  modal.addEventListener('click', (e) => { if (e.target === modal) modal.close(); }); // click on the backdrop
  $('refreshLib').addEventListener('click', async () => { await loadFolders(); if (state.openFolder) openFolder(state.openFolder); });

  $('files').append(emptyState('headphones', 'Nothing to play yet', 'Open a folder to see and play its chapters.'));
  renderLog([]);
  init();
})();
