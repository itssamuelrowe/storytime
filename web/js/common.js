// Shared helpers: nav behaviour, API wrapper, toasts.
(function () {
  const nav = document.getElementById('nav');
  const toggle = document.getElementById('navToggle');
  const menu = document.getElementById('navMenu');
  if (nav) {
    const onScroll = () => nav.classList.toggle('scrolled', window.scrollY > 4);
    onScroll();
    window.addEventListener('scroll', onScroll, { passive: true });
  }
  if (toggle && menu) {
    toggle.addEventListener('click', () => {
      const open = menu.classList.toggle('open');
      toggle.setAttribute('aria-expanded', String(open));
    });
  }

  async function api(path, options = {}) {
    const res = await fetch('api/' + path, options);
    let data = null;
    try { data = await res.json(); } catch (_) { /* non-JSON error body */ }
    if (!res.ok) throw new Error((data && data.error) || `Request failed (${res.status})`);
    return data;
  }

  let toastTimer;
  function toast(message, isError = false) {
    let el = document.getElementById('toast');
    if (!el) {
      el = document.createElement('div');
      el.id = 'toast';
      el.setAttribute('role', 'status');
      document.body.appendChild(el);
    }
    el.className = 'toast' + (isError ? ' err' : '');
    el.textContent = message;
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 4500);
  }

  // Tooltips for any element with data-tip (the "i" buttons). One shared bubble.
  const tip = document.createElement('div');
  tip.className = 'tooltip';
  tip.id = 'tooltip';
  tip.setAttribute('role', 'tooltip');
  tip.hidden = true;
  document.body.appendChild(tip);
  let tipTarget = null;

  function showTip(target) {
    tipTarget = target;
    tip.textContent = target.dataset.tip;
    tip.hidden = false;
    target.setAttribute('aria-describedby', 'tooltip');
    const r = target.getBoundingClientRect();
    const w = tip.offsetWidth, h = tip.offsetHeight, gap = 10, margin = 8;
    let top = r.top - h - gap;
    let place = 'top';
    if (top < margin) { top = r.bottom + gap; place = 'bottom'; }
    let left = r.left + r.width / 2 - w / 2;
    left = Math.max(margin, Math.min(left, window.innerWidth - w - margin));
    tip.style.top = `${top}px`;
    tip.style.left = `${left}px`;
    tip.style.setProperty('--arrow-x', `${r.left + r.width / 2 - left}px`);
    tip.dataset.place = place;
  }
  function hideTip() {
    if (tipTarget) tipTarget.removeAttribute('aria-describedby');
    tipTarget = null;
    tip.hidden = true;
  }
  const tipEl = (e) => (e.target.closest ? e.target.closest('[data-tip]') : null);
  document.addEventListener('mouseover', (e) => { const t = tipEl(e); if (t) showTip(t); });
  document.addEventListener('mouseout', (e) => { if (tipEl(e)) hideTip(); });
  document.addEventListener('focusin', (e) => { const t = tipEl(e); if (t) showTip(t); });
  document.addEventListener('focusout', (e) => { if (tipEl(e)) hideTip(); });
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') hideTip(); });
  // Touch screens have no hover: a tap toggles the bubble.
  document.addEventListener('click', (e) => {
    const t = tipEl(e);
    if (t && t.classList.contains('info')) { e.preventDefault(); e.stopPropagation(); tipTarget === t && !tip.hidden && e.detail === 0 ? hideTip() : showTip(t); }
    else hideTip();
  }, true);
  window.addEventListener('scroll', hideTip, { passive: true });
  window.addEventListener('resize', hideTip);

  // Copy buttons next to code blocks (setup steps on both pages).
  document.querySelectorAll('.code-block .copy').forEach((btn) => btn.addEventListener('click', async () => {
    const pre = btn.parentElement.querySelector('pre');
    try {
      await navigator.clipboard.writeText(pre.textContent);
      btn.textContent = 'Copied';
    } catch (_) {
      const range = document.createRange();
      range.selectNodeContents(pre);
      getSelection().removeAllRanges();
      getSelection().addRange(range);
      btn.textContent = 'Press Ctrl+C';
    }
    setTimeout(() => { btn.textContent = 'Copy'; }, 1800);
  }));

  window.Storytime = { api, toast };
})();
