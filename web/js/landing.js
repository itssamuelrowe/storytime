// Landing page motion: scroll reveals, animated waveforms, bars that fill in.
(function () {
  // On the hosted site (not served by server.py) the dashboard is only a preview.
  const local = ['localhost', '127.0.0.1', '[::1]', '::1'].includes(location.hostname);
  if (!local) {
    document.querySelectorAll('[data-hosted-label]').forEach((el) => { el.textContent = el.dataset.hostedLabel; });
    document.querySelectorAll('.demo-note').forEach((el) => { el.hidden = false; });
  }

  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  // Waveforms: bars with staggered heights and delays (CSS does the movement).
  document.querySelectorAll('.wave').forEach((wave) => {
    const n = Number(wave.dataset.bars) || 40;
    for (let i = 0; i < n; i++) {
      const bar = document.createElement('span');
      const shape = 0.25 + 0.75 * Math.abs(Math.sin(i * 0.55) * Math.cos(i * 0.21));
      bar.style.setProperty('--h', (shape * 100).toFixed(0) + '%');
      bar.style.setProperty('--delay', ((i * 83) % 1200) + 'ms');
      bar.style.setProperty('--dur', 900 + ((i * 137) % 700) + 'ms');
      wave.append(bar);
    }
  });

  // The sample waveform only dances while the audio plays.
  const audio = document.getElementById('sampleAudio');
  const heroWave = document.getElementById('heroWave');
  if (audio && heroWave) {
    audio.addEventListener('play', () => heroWave.classList.add('playing'));
    ['pause', 'ended'].forEach((t) => audio.addEventListener(t, () => heroWave.classList.remove('playing')));
  }

  // Hero glow: pause when scrolled away, and drift slightly toward the pointer.
  const hero = document.querySelector('.hero');
  if (hero && !reduce && 'IntersectionObserver' in window) {
    new IntersectionObserver(([e]) => hero.classList.toggle('offscreen', !e.isIntersecting)).observe(hero);
    {
      hero.addEventListener('pointermove', (e) => {
        if (e.pointerType !== 'mouse') return; // no parallax on touch
        const r = hero.getBoundingClientRect();
        hero.style.setProperty('--px', ((e.clientX - r.left) / r.width - 0.5) * 40 + 'px');
        hero.style.setProperty('--py', ((e.clientY - r.top) / r.height - 0.5) * 30 + 'px');
      });
      hero.addEventListener('pointerleave', () => { hero.style.setProperty('--px', '0px'); hero.style.setProperty('--py', '0px'); });
    }
  }

  // Reveal on scroll.
  const items = document.querySelectorAll('.reveal');
  if (reduce || !('IntersectionObserver' in window)) {
    items.forEach((el) => el.classList.add('in'));
    return;
  }
  const io = new IntersectionObserver((entries) => {
    for (const e of entries) {
      if (e.isIntersecting) { e.target.classList.add('in'); io.unobserve(e.target); }
    }
  }, { threshold: 0.15, rootMargin: '0px 0px -40px 0px' });
  items.forEach((el) => io.observe(el));
})();
