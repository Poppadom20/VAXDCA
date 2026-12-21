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

  // Bottom of a position card: progress towards the +10% price, then the entry steps
  function ladder(h) {
    const floor = h.stop_order || h.avg;
    const lo = Math.min(floor, h.avg, h.price), hi = Math.max(h.target, h.price);
    const at = p => Math.max(0, Math.min(100, (p - lo) / (hi - lo || 1) * 100));
    const hit = h.price >= h.target;
    const under = h.price < h.avg;
    const toGo = (h.target / h.price - 1) * 100;
    const headline = hit ? `+${h.target_pct}% touched: needs to close there`
      : under ? `${((1 - h.price / h.avg) * 100).toFixed(1)}% below your average`
      : `${toGo.toFixed(1)}% to go to +${h.target_pct}%`;
    const from = Math.min(at(h.avg), at(h.price)), to = Math.max(at(h.avg), at(h.price));
    const state = {filled: ['bi-check-circle-fill', 'Bought'], order: ['bi-clock-fill', 'Order placed'], open: ['bi-circle', 'No order']};

    const exit = `
      <div class="exit-head"><span>Next milestone</span><b class="${under ? 'down' : 'up'}">${headline}</b></div>
      <div class="exit-track">
        <div class="exit-fill ${under ? 'down' : 'up'}" style="left:${from}%;width:${to - from}%"></div>
        <span class="exit-tick avg" style="left:${at(h.avg)}%" title="Average ${usd(h.avg)}"></span>
        ${h.stop_order ? `<span class="exit-tick stop" style="left:${at(h.stop_order)}%" title="Stop ${usd(h.stop_order)}"></span>` : ''}
        <span class="exit-tick target" style="left:${at(h.target)}%" title="Target ${usd(h.target)}"></span>
        <span class="exit-now" style="left:${at(h.price)}%" title="Now ${usd(h.price)}"></span>
      </div>
      <div class="exit-legend">
        <span><i class="k avg"></i>Average <b>${usd(h.avg)}</b></span>
        ${h.stop_order ? `<span><i class="k stop"></i>Stop <b>${usd(h.stop_order)}</b></span>`
          : h.stop_suggested ? `<span class="suggest"><i class="k stop"></i>Set a stop at <b>${usd(h.stop_suggested)}</b></span>` : ''}
        <span class="ms-auto"><i class="k target"></i>Next (+${h.target_pct}%) <b>${usd(h.target)}</b></span>
      </div>`;

    const milestone = `
      <div class="exit-next">When a day closes at <b>${usd(h.target)}</b>, ${h.stop_order ? 'move your stop to' : 'set a stop at'} <b>${usd(h.next_stop)}</b></div>`;

    // Where this run could get to: past rises applied to this fall's low
    const r = h.rebound;
    const run = (label, rise, cls) => {
      const p = r.low * (1 + rise), passed = h.price >= p;
      return `<div class="${cls}"><span>${label}</span><b>${usd(p)}</b>
        <span>${passed ? 'already passed' : `${Math.round((p / h.price - 1) * 100)}% above now`}</span></div>`;
    };
    const history = r && r.low ? `
      <div class="exit-head mt-3"><span>Where this run could reach</span><span>${r.count} past rise${r.count === 1 ? '' : 's'}, 5 years</span></div>
      <div class="rises">${run('Smallest', r.low_rise, '')}${run('Typical', r.typical, 'mid')}${run('Biggest', r.high_rise, '')}</div>
      <div class="rise-note">Past rises applied to this fall's low of <b>${usd(r.low)}</b>. A guide, not a forecast.</div>` : '';

    const steps = h.levels.length ? `
      <div class="exit-head mt-3"><span>Entry plan · ${h.calc}%</span><span>high ${usd(h.mrh)}</span></div>
      <div class="steps" style="grid-template-columns:repeat(${h.levels.length > 4 ? 3 : h.levels.length}, 1fr)">
        ${h.levels.map(l => `<div class="step ${l.state}">
          <span class="lvl">-${l.level}%</span><b>${usd(l.price)}</b>
          <span class="st"><i class="bi ${state[l.state][0]}"></i> ${state[l.state][1]}</span></div>`).join('')}
      </div>` : '';
    return exit + milestone + history + steps;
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
