// Dashboard: the Today panel and a price ladder on each position card
(function () {
  'use strict';
  const list = document.getElementById('today-list');
  if (!list) return;

  const esc = s => String(s).replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
  const money = v => `${v < 0 ? '-' : ''}£${Math.abs(v).toLocaleString('en-GB', {maximumFractionDigits: 0})}`;
  const usd = v => `$${v.toFixed(2)}`;
  const ICONS = {stop: 'bi-shield-check', sell: 'bi-cash-coin', cancel: 'bi-x-octagon', ready: 'bi-lightning-charge-fill', results: 'bi-calendar-event'};

  function panel(data) {
    document.getElementById('today-sub').textContent =
      `${data.free_slots} free slot${data.free_slots === 1 ? '' : 's'} · ${money(data.available)} available`;
    if (!data.actions.length) {
      list.innerHTML = '<div class="today-empty"><i class="bi bi-check-circle"></i> Nothing to do right now.</div>';
      return;
    }
    list.innerHTML = data.actions.map(a => `
      <a class="today-item t-${a.kind}" href="${a.symbol ? '/position/' + esc(a.symbol) : '/import'}">
        <i class="bi ${ICONS[a.kind]}"></i>
        <span><b>${esc(a.title)}</b><small>${esc(a.detail)}</small></span>
      </a>`).join('');
  }

  function ladder(h) {
    const marks = h.levels.map(l => ({p: l.price, cls: 'lv ' + l.state, top: `-${l.level}%`}));
    marks.push({p: h.avg, cls: 'avg', bottom: 'avg'});
    marks.push({p: h.target, cls: 'target', bottom: '+10%'});
    if (h.stop_order) marks.push({p: h.stop_order, cls: 'stop', bottom: 'stop'});
    marks.push({p: h.price, cls: 'now', bottom: 'now'});
    const prices = marks.map(m => m.p);
    const lo = Math.min(...prices) * 0.98, hi = Math.max(...prices) * 1.02;
    const at = p => ((p - lo) / (hi - lo) * 100).toFixed(2);
    // Labels under the line drop to a second row when two would overlap
    const below = marks.filter(m => m.bottom).sort((a, b) => a.p - b.p);
    let last = [-99, -99];
    below.forEach(m => {
      const x = +at(m.p), row = x - last[0] >= 11 ? 0 : 1;
      m.row = row; last[row] = x;
    });
    const state = {filled: 'bought', order: 'order placed', open: 'no order yet'};
    return `<div class="ladder">
      <div class="ladder-line"></div>
      ${marks.map(m => `<div class="pin ${m.cls}" style="left:${at(m.p)}%" title="${usd(m.p)}">
        ${m.top ? `<span class="top">${m.top}</span>` : ''}<i></i>
        ${m.bottom ? `<span class="bottom r${m.row}">${m.bottom}<br>${usd(m.p)}</span>` : ''}</div>`).join('')}
    </div>
    <div class="ladder-key">${h.levels.map(l => `<span class="${l.state}">-${l.level}% ${usd(l.price)} · ${state[l.state]}</span>`).join('')}
      ${h.stop_suggested ? `<span class="stopk">suggested stop ${usd(h.stop_suggested)}</span>` : ''}</div>`;
  }

  async function load() {
    try {
      const r = await fetch('/api/today');
      if (!r.ok) throw new Error(r.status);
      const data = await r.json();
      panel(data);
      data.holdings.forEach(h => {
        const card = document.querySelector(`.pos-card[data-sym="${h.symbol}"][data-account="${h.account_id}"]`);
        if (!card) return;
        let box = card.querySelector('.ladder-box');
        if (!box) { box = document.createElement('div'); box.className = 'ladder-box'; card.appendChild(box); }
        box.innerHTML = ladder(h);
      });
    } catch (e) {
      list.innerHTML = '<div class="today-empty">Couldn\'t load today\'s actions. Refresh to try again.</div>';
    }
  }

  load();
  setInterval(load, 120000);
})();
