/* Dashboard animations: themed card artwork, entrance, count-up and change flashes.
   Purely decorative: the figures are right even if this file fails to load. */
(function () {
  const still = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

  // ---- count-up / flash ----------------------------------------------------
  const NUM = /-?\d[\d,]*(\.\d+)?/;
  const parse = t => { const m = t.match(NUM); return m ? parseFloat(m[0].replace(/,/g, '')) : null; };
  function tween(el, text, from) {
    const m = text.match(NUM);
    if (!m || still) { el.textContent = text; return; }
    const to = parse(text), dp = m[1] ? m[1].length - 1 : 0, t0 = performance.now(), dur = 900;
    const grouped = m[0].includes(',') || Math.abs(to) >= 1000 && text.includes('£');
    cancelAnimationFrame(el._raf);
    (function step(now) {
      const k = Math.min(1, Math.max(0, (now - t0) / dur)), v = from + (to - from) * (1 - Math.pow(1 - k, 3));
      el.textContent = k === 1 ? text : text.replace(NUM, v.toLocaleString('en-GB',
        { minimumFractionDigits: dp, maximumFractionDigits: dp, useGrouping: grouped }));
      if (k < 1) el._raf = requestAnimationFrame(step);
    })(t0);
    clearTimeout(el._done);                                   // background tabs pause frames
    el._done = setTimeout(() => { cancelAnimationFrame(el._raf); el.textContent = text; }, dur + 200);
  }
  window.vaxSet = function (el, text) {
    const prev = el._target;
    if (prev === text) return;
    el._target = text;
    const to = parse(text), was = prev === undefined ? null : parse(prev);
    tween(el, text, was === null ? 0 : was);
    if (was !== null && to !== null && to !== was && !still) {
      el.classList.remove('fx-up', 'fx-down'); void el.offsetWidth;
      el.classList.add(to > was ? 'fx-up' : 'fx-down');
    }
  };

  // ---- card artwork ----------------------------------------------------------
  const svg = body => `<svg viewBox="0 0 64 48" width="64" height="48" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">${body}</svg>`;
  const tiles = [...document.querySelectorAll('.tile')];
  const slots = () => {
    const t = tiles.find(x => x.querySelector('.g-label').textContent.trim() === 'Positions held');
    const held = parseInt(t.querySelector('.v').textContent, 10) || 0;
    const all = parseInt((t.querySelector('.sub').textContent.match(/\d+/) || [4])[0], 10);
    return Array.from({ length: Math.min(all, 8) }, (_, i) =>
      `<i class="${i < held ? 'on' : ''}" style="animation-delay:${i * .25}s"></i>`).join('');
  };
  const ART = {
    // coin dropping into a piggy bank
    'Deposited': () => svg('<circle class="a-coin" cx="32" cy="8" r="6"/><path d="M14 30c0-9 8-13 18-13s18 4 18 13c0 5-2 8-6 10v5h-6v-3H26v3h-6v-5c-4-2-6-5-6-10z"/><path d="M27 21h10"/>'),
    // bank notes floating
    'Cash': () => svg('<g class="a-float"><rect x="10" y="10" width="42" height="22" rx="4" opacity=".45"/></g><g class="a-float2"><rect x="14" y="18" width="42" height="22" rx="4"/><circle cx="35" cy="29" r="5"/></g>'),
    // growing bars
    'Invested': () => svg('<path class="a-bar" style="animation-delay:0s" d="M14 42V30"/><path class="a-bar" style="animation-delay:.2s" d="M26 42V22"/><path class="a-bar" style="animation-delay:.4s" d="M38 42V26"/><path class="a-bar" style="animation-delay:.6s" d="M50 42V10"/>'),
    // trophy with sparkles
    'Realised': () => svg('<path d="M22 8h20v10a10 10 0 01-20 0zM22 11h-7c0 7 3 10 8 10M42 11h7c0 7-3 10-8 10M32 28v8M24 42h16M27 36h10"/><path class="a-spark" d="M54 30v8M50 34h8"/><path class="a-spark" style="animation-delay:.8s" d="M10 28v6M7 31h6"/>'),
    // live price trace
    'Unrealised': () => svg('<path class="a-draw" pathLength="100" d="M4 34l9-6 8 9 10-21 9 14 8-8 12-12"/><circle class="a-blip" cx="60" cy="10" r="3" fill="currentColor"/>'),
    // percentages rising
    'Interest': () => ['', '', ''].map((_, i) => `<b class="a-pct" style="left:${i * 20}px;animation-delay:${i * .9}s">%</b>`).join(''),
    'Positions held': () => `<span class="a-slots">${slots()}</span>`,
    // radar sweep
    'Signals active': () => '<span class="a-radar"><i></i></span>',
    // buys and sells
    'Trades': () => svg('<g class="a-buy"><path d="M22 38V12M14 20l8-8 8 8"/></g><g class="a-sell"><path d="M44 12v26M36 30l8 8 8-8"/></g>'),
    // pound <-> dollar
    'GBP / USD': () => '<span class="a-fx"><span class="ring"></span><b>£</b><b>$</b></span>',
  };
  tiles.forEach(t => {
    const make = ART[t.querySelector('.g-label').textContent.trim()];
    if (!make) return;
    const art = document.createElement('div');
    art.className = 'fx-art'; art.setAttribute('aria-hidden', 'true'); art.innerHTML = make();
    t.appendChild(art);
  });

  // portfolio card: a chart line that keeps drawing itself
  const hero = document.querySelector('.hero');
  if (hero) hero.insertAdjacentHTML('beforeend',
    '<svg class="hero-line" aria-hidden="true" viewBox="0 0 400 80" preserveAspectRatio="none">' +
    '<path class="area" d="M0 70L40 62L80 66L130 48L175 55L230 34L275 40L330 20L400 8V80H0Z"/>' +
    '<path class="line" pathLength="100" d="M0 70L40 62L80 66L130 48L175 55L230 34L275 40L330 20L400 8"/></svg>');

  // staggered entrance
  if (!still) {
    document.querySelectorAll('.hero, .tile, #positions-container .pos-card').forEach((el, i) => {
      el.classList.add('fx-in'); el.style.animationDelay = (i * 60) + 'ms';
      el.addEventListener('animationend', e => { if (e.animationName === 'fx-in') el.classList.remove('fx-in'); });
    });
    // count up the figures the server rendered
    ['Positions held', 'Signals active', 'Trades', 'GBP / USD'].forEach(name => {
      const t = tiles.find(x => x.querySelector('.g-label').textContent.trim() === name);
      if (t) { const v = t.querySelector('.v'); window.vaxSet(v, v.textContent.trim()); }
    });
  }
})();
