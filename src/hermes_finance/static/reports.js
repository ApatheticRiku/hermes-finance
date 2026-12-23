/* Reports (0.5, B2): the Spending year view, Cash flow and Forecast pages, approved on the round-3 mock board
 * (hermes-finance-reports-cash-4c710f19113adaf6: Spending C heatmap + KPI rail, Cash flow B money flow, Forecast A
 * balance line, at 390 px and up).
 *
 * Data: GET /api/reports/spending, /cashflow, /forecast and /activity, drawn only from reports.py's functions. Forecast
 * choices save through POST /api/settings. Every number and every
 * name is a text node built with h()/sv(); nothing here writes HTML, and the charts are createElementNS from numbers.
 * No percentage on the forecast (q6): the two lines are named, never a confidence band. */
(window.HF_EXT = window.HF_EXT || []).push((X) => {
  'use strict';
  const {$, h, fill, sv, icon, glyph, card, money, money2, bigMoney, plural, monthName, monthLabel, monthShort,
    thisMonth, fmtDate, moneyIn, RGB, ACC, OK, WARN, BAD, PAGES, S, RENDER, api, post, toast, route,
    errorCard, skel, lnk, pill, msgBox, ibadge, rgbOf, HOOKS, todayISO, currencyDigits, LOC} = X;

  PAGES.reports = 'Reports';

  const VIEWS = [['spending', 'Spending'], ['cashflow', 'Cash flow'], ['forecast', 'Forecast']];
  const MONTH_RE = /^\d{4}-(0[1-9]|1[0-2])$/;
  const REP = {view: 'spending', key: '', open: null, busy: false, shown: '', sc: {}, fc: {}};
  const FORECAST_CHOICES = [30, 60, 90];
  const pct1 = (n) => (n == null ? '—' : `${Number(n).toFixed(1)}%`);
  const pct0 = (n) => (n == null ? '—' : `${Math.round(Number(n))}%`);
  const signedSpend = (n) => (n < 0 ? `−${money2(-n)}` : money2(n));
  const shortMonth = (m) => monthShort(m);
  const monthText = (m) => monthLabel(m);
  const RGB_OF = (value, fallback) => (typeof value === 'string' && /^\d{1,3},\d{1,3},\d{1,3}$/.test(value) ? value : fallback);

  // The helper text of a card lives behind its ⓘ (a details popover that opens in place), never under the heading.
  function info(paras, cls, title) {
    const list = (Array.isArray(paras) ? paras : [paras]).filter(Boolean);
    if (!list.length) return null;
    return h('details', {class: `vx-i${cls ? ` ${cls}` : ''}`},
      h('summary', {'aria-label': title ? `About ${title}` : 'About this card'}, icon('info')),
      h('div', {class: 'vx-pop', role: 'note'}, list.map((t) => h('p', {}, t))));
  }
  const closeInfo = (except) => document.querySelectorAll('.vx-i[open]').forEach((el) => { if (el !== except) el.removeAttribute('open'); });
  document.addEventListener('click', (e) => closeInfo(e.target.closest ? e.target.closest('.vx-i') : null));
  document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeInfo(null); });

  function shiftMonth(m, n) {
    const k = Number(m.slice(0, 4)) * 12 + Number(m.slice(5, 7)) - 1 + n;
    return `${Math.floor(k / 12)}-${String((k % 12) + 1).padStart(2, '0')}`;
  }

  // SVG text keeps its 13px only when one viewBox unit is one CSS pixel: every chart's width is the card's own width.
  function chartW() {
    const page = ($('page') && $('page').clientWidth) || innerWidth;
    return Math.max(280, page - (innerWidth < 1024 ? 30 : 44));
  }

  // The window the pill (the Transactions control, in the page header) shows. Spending and Cash flow: a month (default),
  // Nd, a custom range or all time; Forecast: the next 30, 60 or 90 days, or up to a date.
  const ISO_RE = /^\d{4}-\d{2}-\d{2}$/;
  function viewOf() {
    const v = S.params.get('view');
    return VIEWS.some(([k]) => k === v) ? v : 'spending';
  }

  function monthOf() {
    const m = S.params.get('month');
    return m && MONTH_RE.test(m) && m <= thisMonth() ? m : thisMonth();
  }

  function windowOf() {
    const view = viewOf();
    const p = S.params;
    if (view === 'forecast') {
      const until = ISO_RE.test(p.get('until') || '') ? p.get('until') : '';
      const days = FORECAST_CHOICES.includes(Number(p.get('days'))) ? Number(p.get('days')) : 30;
      return until ? {view, kind: 'until', until} : {view, kind: 'days', days};
    }
    const since = p.get('since') || '', until = p.get('until') || '';
    if (p.get('window') === 'all') return {view, kind: 'all'};
    if (/^\d{1,3}d$/.test(since) && !until) return {view, kind: 'days', since, n: parseInt(since, 10)};
    if (ISO_RE.test(since) && ISO_RE.test(until)) return {view, kind: 'range', since, until};
    return {view, kind: 'month', month: monthOf()};
  }

  // the query a window sends, and the hash pieces that keep it
  function windowParams(w) {
    if (w.view === 'forecast') return w.kind === 'until' ? {until: w.until} : {days: w.days};
    if (w.kind === 'all') return {window: 'all'};
    if (w.kind === 'days') return {since: w.since};
    if (w.kind === 'range') return {since: w.since, until: w.until};
    return {month: w.month};
  }

  function reportsHash(view, params) {
    const q = new URLSearchParams({view});
    for (const [k, v] of Object.entries(params || {})) if (v) q.set(k, v);
    return `#/reports?${q.toString()}`;
  }

  function go(view, params) {
    location.hash = reportsHash(view, params);
  }

  function windowLabel(w, shown) {
    if (w.view === 'forecast') return w.kind === 'until' ? `Until ${fmtDate(w.until)}` : `Next ${w.days} days`;
    const tail = shown ? ` · ${shown}` : '';          // Spending draws whole months: say which
    if (w.kind === 'all') return `All time${tail}`;
    if (w.kind === 'days') return `Last ${w.n} days${tail}`;
    if (w.kind === 'range') return `${fmtDate(w.since)} – ${fmtDate(w.until)}${tail}`;
    if (w.view === 'spending') return w.month === thisMonth() ? 'Last 12 months' : `12 months to ${monthText(w.month)}`;
    return monthText(w.month);
  }

  // The pill itself is the app header's own (#mon, the Transactions control); app.js calls this to label it.
  function drawWindow() {
    if (S.page !== 'reports') return;
    const w = windowOf();
    const mon = $('mon');
    const fixed = w.view === 'forecast' || w.kind !== 'month';          // no month to step to
    $('mprev').hidden = $('mnext').hidden = fixed;
    fill($('monl'), windowLabel(w, REP.shown), icon('chevd'));
    const away = w.view === 'forecast' ? !(w.kind === 'days' && w.days === 30) : w.kind !== 'month';
    document.getElementById('rgclear')?.remove();
    if (away) {
      mon.append(h('button', {id: 'rgclear', type: 'button', 'aria-label': w.view === 'forecast' ? 'Back to 30 days' : 'Back to months',
        onclick: () => { go(w.view, {}); $('monl').focus(); }}, icon('x')));
    }
  }

  // --- the time-window sheet: the Transactions one (same classes, same layout), with this page's choices ------------
  let sheet = null;
  function closeWindow() {
    if (!sheet) return;
    const {root, scrim, stop} = sheet;
    stop();
    root.remove(); scrim.remove(); sheet = null;
    const t = $('monl');
    if (t) { t.setAttribute('aria-expanded', 'false'); HFPopClose.focus(t); }
  }

  function openWindow() {
    if (S.page !== 'reports') return;
    if (sheet) { closeWindow(); return; }
    const w = windowOf();
    const forecast = w.view === 'forecast';
    const today = todayISO();
    const choose = (params) => { closeWindow(); go(w.view, params); };
    let year = Number((w.kind === 'month' ? w.month : thisMonth()).slice(0, 4));
    const months = h('div', {class: 'rgmg'});
    const yearLabel = h('b');
    const thisYear = Number(thisMonth().slice(0, 4));
    let prevYear, nextYear;
    function drawMonths() {
      yearLabel.textContent = year;
      if (prevYear) prevYear.disabled = year <= 1901;
      if (nextYear) nextYear.disabled = year >= thisYear;
      fill(months, Array.from({length: 12}, (_, i) => {
        const m = `${year}-${String(i + 1).padStart(2, '0')}`;
        return h('button', {class: 'rgm', type: 'button', disabled: m > thisMonth(),
          'aria-pressed': String(w.kind === 'month' && m === w.month), onclick: () => choose({month: m})}, monthShort(m));
      }));
    }
    const from = h('input', {type: 'date', id: 'rgfrom', min: '1900-01-01', max: today, required: true,
      value: w.kind === 'range' ? w.since : `${monthOf()}-01`});
    const to = h('input', {type: 'date', id: 'rgto', min: '1900-01-01', max: today, required: true,
      value: w.kind === 'range' ? w.until : today});
    const horizon = new Date(); horizon.setDate(horizon.getDate() + 89);   // the 90th day, counting today
    const tomorrow = new Date(); tomorrow.setDate(tomorrow.getDate() + 1);
    const iso = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
    const until = h('input', {type: 'date', id: 'rguntil', min: iso(tomorrow), max: iso(horizon), required: true,
      value: w.kind === 'until' ? w.until : iso(horizon)});
    const form = h('form', {class: 'rgc', onsubmit: (e) => {
      e.preventDefault();
      const span = (Number(to.value.slice(0, 4)) - Number(from.value.slice(0, 4))) * 12 + Number(to.value.slice(5, 7)) - Number(from.value.slice(5, 7)) + 1;
      if (!forecast) {
        to.setCustomValidity(from.value > to.value ? 'To must be on or after From.'
          : w.view === 'spending' && span > 24 ? 'Spending shows at most 24 months.' : '');
      }
      if (!form.reportValidity()) return;
      choose(forecast ? {until: until.value} : {since: from.value, until: to.value});
    }}, h('b', {class: 'rgch'}, forecast ? 'Custom end date' : 'Custom range'),
      forecast ? h('label', {for: 'rguntil'}, 'Until', until)
        : [h('label', {for: 'rgfrom'}, 'From', from), h('label', {for: 'rgto'}, 'To', to)],
      h('button', {class: 'btn w rgapply', type: 'submit'}, 'Show'));
    for (const input of [from, to, until]) input.addEventListener('input', () => to.setCustomValidity(''));
    const quick = forecast
      ? FORECAST_CHOICES.map((n) => h('button', {type: 'button', 'aria-label': `Next ${n} days`,
        'aria-pressed': String(w.kind === 'days' && w.days === n), onclick: () => choose({days: n})}, `${n}d`))
      : [7, 30, 90, 'all'].map((n) => h('button', {type: 'button', 'aria-label': n === 'all' ? 'All time' : `Last ${n} days`,
        'aria-pressed': String(n === 'all' ? w.kind === 'all' : w.kind === 'days' && w.n === n),
        onclick: () => choose(n === 'all' ? {window: 'all'} : {since: `${n}d`})}, n === 'all' ? 'All time' : `${n}d`));
    const anchor = $('monl').getBoundingClientRect();
    const root = h('div', {class: 'rgpicker', style: {'--rg-left': `${Math.max(12, Math.min(anchor.left, innerWidth - 372))}px`,
      '--rg-top': `${anchor.bottom + 8}px`}, role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Time window', tabindex: '-1'},
      h('div', {class: 'rghd'}, h('h2', {}, 'Time window'), h('button', {class: 'ib', type: 'button',
        'aria-label': 'Close time window', onclick: closeWindow}, icon('x'))),
      forecast ? null : [h('h3', {}, 'Month'), h('div', {class: 'rgyr'},
        prevYear = h('button', {type: 'button', 'aria-label': 'Previous year', onclick: () => { year = Math.max(1901, year - 1); drawMonths(); }}, icon('chevl')),
        yearLabel,
        nextYear = h('button', {type: 'button', 'aria-label': 'Next year',
          onclick: () => { year = Math.min(thisYear, year + 1); drawMonths(); }}, icon('chevr'))), months],
      h('h3', {}, forecast ? 'Next' : 'Quick range'), h('div', {class: 'rgpills'}, quick), form);
    root.addEventListener('keydown', (e) => { if (e.key === 'Escape') { e.preventDefault(); closeWindow(); } else X.trapFocus(e, root); });
    const scrim = h('div', {class: 'rgscrim', onclick: closeWindow});
    document.body.append(scrim, root);
    sheet = {root, scrim, stop: HFPopClose.watch({root, trigger: () => $('monl'), close: closeWindow})};
    $('monl').setAttribute('aria-expanded', 'true');
    if (!forecast) drawMonths();
    root.focus();
  }
  window.addEventListener('hashchange', closeWindow);
  HOOKS.repWindow = {draw: drawWindow, open: openWindow};

  // --- the bar above every view: the three pages ---------------------------------------------------------------
  function topBar(view) {
    const tabs = VIEWS.map(([key, label]) => h('button', {type: 'button', 'aria-pressed': String(key === view),
      onclick: () => go(key, key === 'forecast' ? REP.fc : REP.sc)}, label));
    return h('div', {class: 'rp-bar'}, h('div', {class: 'seg rp-views'}, ...tabs));
  }

  function heading(title, note) {
    return h('div', {class: 'rp-head'}, h('h2', {}, title), note ? h('p', {class: 'rp-note'}, note) : null);
  }

  // What the data covers, in words: a month, a range of days, or all time.
  function periodText(d) {
    const w = d.window || {};
    if (w.kind === 'month') return monthText(d.month);
    if (w.kind === 'all') return 'All time';
    return `${fmtDate(d.period.start)} – ${fmtDate(d.period.end)}`;
  }

  // --- the page --------------------------------------------------------------------------------------------------
  function renderReports() {
    const w = windowOf();
    const view = w.view;
    const key = S.params.toString();
    REP.view = view; REP.key = key; REP.open = null; REP.busy = false; REP.shown = '';
    if (view === 'forecast') REP.fc = windowParams(w); else REP.sc = windowParams(w);
    const body = h('div', {class: 'rp-body', 'aria-busy': 'true'}, h('span', {class: 'skel sk-card'}));
    fill($('page'), topBar(view), body);
    drawWindow();
    const path = {spending: '/api/reports/spending', cashflow: '/api/reports/cashflow', forecast: '/api/reports/forecast'}[view];
    async function refreshInflows(focusId) {
      try {
        const d = await api(path, windowParams(w));
        if (!body.isConnected) return;
        fill(body, drawForecast(d, refreshInflows, true));
        ($(focusId) || $('rp-inflows-summary'))?.focus();
      } catch (e) {
        if (body.isConnected) fill(body, errorCard(e, () => refreshInflows(focusId)));
      }
    }
    return api(path, windowParams(w)).then((d) => {
      body.removeAttribute('aria-busy');
      if (REP.view !== view || REP.key !== key) return;   // a newer tap already drew
      if (view === 'spending' && d.window && d.window.kind !== 'month' && d.year.months.length) {
        const ms = d.year.months, a = ms[0].month, z = ms[ms.length - 1].month;
        REP.shown = `${monthShort(a)}${a.slice(0, 4) === z.slice(0, 4) ? '' : ` ${a.slice(0, 4)}`} – ${monthShort(z)} ${z.slice(0, 4)}`;
        drawWindow();
      }
      fill(body, view === 'forecast' ? drawForecast(d, refreshInflows)
        : (view === 'spending' ? drawSpending : drawCashflow)(d, d.month));
    }).catch((e) => {
      body.removeAttribute('aria-busy');
      fill(body, errorCard(e, () => renderReports()));
    });
  }

  // --- Spending: the year heatmap and the KPI rail (C) -----------------------------------------------------------
  function drawSpending(d, month) {
    const y = d.year;
    const selected = d.totals ? h('p', {class: 'rp-note rp-selection'}, `${periodText(d)} · Net spending: `,
      h('b', {class: 'v'}, money2(d.totals.net))) : null;
    if (!y.data_from) {
      return [selected, h('div', {class: 'rp-rc'}, h('section', {class: 'card rp-heat'},
        h('h3', {}, h('span', {class: 'ttl'}, 'Year view')),
        msgBox('No transactions yet', 'Reports fill in after the first sync or a CSV import.')))];
    }
    const out = [h('div', {class: 'rp-rc'})];
    const n = y.months.length;
    const heat = h('section', {class: 'card rp-heat'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.acc}}, glyph('calendar')),
        h('span', {class: 'ttl'}, n === 12 ? 'Year view' : `${n}-month view`),
        h('small', {}, `${monthShort(y.months[0].month)} ${y.months[0].month.slice(0, 4)} – ${monthShort(y.months[y.months.length - 1].month)} ${y.months[y.months.length - 1].month.slice(0, 4)}`),
        info(['The heatmap shows whole calendar months. Each cell is spending minus refunds, shaded against that category’s peak.',
          'Tap a category to open its rows in place. The outlined cell is the last month shown.'], '', 'the spending view')),
      heatmapDesktop(y, month),
      h('div', {class: 'rp-legend'}, h('span', {}, `vs. each category’s own ${n}-month peak`),
        h('span', {class: 'rp-ramp'}, 'lower', h('i', {}), 'higher')));
    const phone = phoneCards(y, month);
    heat.append(phone);
    const rail = h('div', {class: 'rp-rail'}, ...kpiCards(y, n));
    out[0].append(rail, heat);
    out.push(monthLine(y));
    const foreign = y.foreign.map((f) => `${f.currency} ${new Intl.NumberFormat(LOC, {
      maximumFractionDigits: currencyDigits(f.currency),
    }).format(f.totals.net)}`).join(' · ');
    if (foreign) out.push(h('p', {class: 'rp-note'}, `For the months shown: ${foreign}. Not added to ${y.currency}.`));
    out.push(HOOKS.leftNote('Spending'));
    return [selected, ...out];
  }

  function heatmapDesktop(y, month) {
    const grid = h('div', {class: 'rp-hm', role: 'table', 'aria-label': 'Spending by category and month',
      style: {'--n': String(y.months.length)}});
    grid.append(h('div', {class: 'rp-hh rp-lab'}, ''));
    const step = y.months.length > 12 ? 2 : 1;   // 13+ columns are narrower than "May": every other label, counted back from the last
    y.months.forEach((m, i) => grid.append(h('div', {class: 'rp-hh' + (m.month === month ? ' on' : ''),
      'aria-label': shortMonth(m.month)}, (y.months.length - 1 - i) % step ? '' : shortMonth(m.month))));
    grid.append(h('div', {class: 'rp-hh rp-tot'}, `${y.months.length} mo`));
    y.categories.forEach((c) => {
      const name = h('div', {class: 'rp-rl'},
        ibadge(c.icon || 'tag', RGB_OF(c.group_rgb, RGB.grey), 's'), h('span', {}, c.category));
      grid.append(name);
      c.months.forEach((cell) => {
        const label = `${c.category}, ${monthText(cell.month)}: ${cell.nodata ? 'no data' : money2(cell.net)}`;
        const canDrill = !cell.nodata && (cell.count ?? (cell.net !== 0));
        const b = h(canDrill ? 'button' : 'div', {
          class: 'rp-c' + (cell.nodata ? ' nodata' : cell.net < 0 ? ' refund' : '') + (cell.month === month ? ' on' : ''),
          type: canDrill ? 'button' : null,
          style: cell.nodata ? null : {'--a': String(Math.max(0.12, cell.alpha))},
          title: label, 'aria-label': label,
          onclick: canDrill ? () => drill(b, c, cell.month) : null,
        }, cell.nodata ? h('span', {class: 'sr'}, 'No data') : null);
        grid.append(b);
      });
      grid.append(h('div', {class: 'rp-tv'}, money2(c.net)));
      const slot = h('div', {class: 'rp-drill', id: `d${c.category_id}`});
      grid.append(slot);
    });
    return grid;
  }

  function phoneCards(y, month) {
    const box = h('div', {class: 'rp-cards'});
    y.categories.forEach((c) => {
      const art = h('article', {class: 'card rp-cat', 'data-cat': c.category});
      const head = h('button', {class: 'rp-cat-b', type: 'button', 'aria-expanded': 'false',
        'aria-label': `${c.category}: ${money2(c.net)} over ${y.months.length} months. Open rows for ${monthText(month)}.`},
        ibadge(c.icon || 'tag', RGB_OF(c.group_rgb, RGB.grey), 's'), h('b', {}, c.category),
        h('span', {class: 'amt v'}, money2(c.net)), icon('chevd'));
      const spark = h('div', {class: 'rp-spark', role: 'img', style: {'--n': String(y.months.length)},
        'aria-label': `${c.category} by month, ${monthShort(y.months[0].month)} to ${monthShort(y.months[y.months.length - 1].month)}`},
        c.months.map((cell) => h('i', {class: (cell.nodata ? 'nd' : '') + (cell.month === month ? ' on' : ''),
          style: cell.nodata ? null : {'--a': String(Math.max(0.12, cell.alpha))}})));
      const slot = h('div', {class: 'rp-drill', id: `p${c.category_id}`});
      head.addEventListener('click', () => {
        art.classList.toggle('open', slot.dataset.open !== month);
        drill(head, c, month, slot);
      });
      art.append(head, spark, slot);
      box.append(art);
    });
    return box;
  }

  // A hero card: centred, its small text behind the ⓘ in the corner.
  function heroCard(title, icn, rgb, value, note, extra, when) {
    return h('section', {class: 'card rp-kpi vx-kpi'}, info(note, 'vx-corner', when ? `${title} ${when}` : title),
      h('span', {class: 'hi vx-hi', style: {'--rgb': rgb}}, glyph(icn)),
      h('h3', {}, h('span', {class: 'ttl'}, title, when ? h('span', {class: 'rp-kpi-when'}, ` ${when}`) : null)),
      value, extra || null);
  }

  function kpiCards(y, n) {
    const k = y.kpis;
    const best = k.best;
    const v = k.most_variable;
    const s = k.savings_rate;
    const last = y.months[y.months.length - 1].month;
    return [
      heroCard(`${n}-month average`, 'linechart', RGB.acc,
        k.average == null ? h('div', {class: 'big v md'}, '—') : bigMoney(k.average),
        k.months ? `spent per month · ${plural(k.months, 'complete month')}` : 'No complete months yet'),
      heroCard('Best month', 'sprout', RGB.ok, h('div', {class: 'big v md rp-name'}, best ? monthName(best.month) : '—'),
        best ? `remaining ${money2(best.remaining)} · ${pct1(best.share)} of income` : 'no month has data yet'),
      heroCard('Most variable', 'bag', RGB.bad, h('div', {class: 'big v md rp-name'}, v ? v.category : '—'),
        v ? `from ${money2(v.from)} to ${money2(v.to)} a month` : 'not enough months yet'),
      heroCard('Savings rate now', 'piggy', RGB.ok, h('div', {class: 'big v md'}, pct1(s.now)),
        [`${n}-month average ${pct1(s.average)}${last === thisMonth() ? ' · this month so far' : ''}`,
          s.delta == null ? null : `${s.delta >= 0 ? 'Above' : 'Below'} the average by ${Math.abs(s.delta).toFixed(1)} pts`])];
  }

  // The chart the mock calls "Net saved per month": now "Remaining after spending" (q2's wording).
  function monthLine(y) {
    const rows = y.months;
    const W = chartW(), H = 150, L = 10, R = 10, T = 16, B = 26;
    const vals = rows.map((r) => r.remaining);
    const max = Math.max(1, ...vals), min = Math.min(0, ...vals);
    const x = (i) => L + (i * (W - L - R)) / Math.max(1, rows.length - 1);
    const yy = (v) => T + ((max - v) * (H - T - B)) / Math.max(1, max - min);
    const pts = vals.map((v, i) => [x(i), yy(v)]);
    const path = pts.map((p, i) => `${i ? 'L' : 'M'}${p[0].toFixed(1)},${p[1].toFixed(1)}`).join('');
    const area = `${path}L${x(vals.length - 1).toFixed(1)},${yy(Math.min(0, min)).toFixed(1)}L${x(0).toFixed(1)},${yy(Math.min(0, min)).toFixed(1)}Z`;
    const svg = sv('svg', {class: 'rp-msvg', viewBox: `0 0 ${W} ${H}`, role: 'img',
      'aria-label': `Remaining after spending per month, ${monthShort(rows[0].month)} to ${monthShort(rows[rows.length - 1].month)}`},
      sv('line', {x1: L, x2: W - R, y1: yy(0).toFixed(1), y2: yy(0).toFixed(1), class: 'rp-axis'}),
      sv('path', {d: area, class: 'rp-area'}),
      sv('path', {d: path, class: 'rp-line'}),
      ...pts.map((p, i) => (rows[i].nodata ? null : sv('circle', {cx: p[0].toFixed(1), cy: p[1].toFixed(1),
        r: i === pts.length - 1 ? 4 : 2.4, class: i === pts.length - 1 ? 'rp-dot now' : 'rp-dot'}))),
      ...rows.map((r, i) => ((i % 2 === 0 || i === rows.length - 1) && !r.nodata
        ? sv('text', {x: x(i).toFixed(1), y: H - 8, class: 'rp-tick',
          'text-anchor': i === 0 ? 'start' : i === rows.length - 1 ? 'end' : 'middle'}, monthShort(r.month))
        : null)));
    const last = rows[rows.length - 1];
    return h('section', {class: 'card rp-month'},
      h('div', {class: 'rp-mhead'},
        h('div', {}, h('b', {}, 'Remaining after spending'), h('span', {class: 'rp-unit'}, 'per month')),
        h('div', {class: 'rp-mnow v'}, money2(last.remaining), h('small', {}, `in ${monthShort(last.month)}`))),
      svg,
      h('p', {class: 'rp-note'}, 'Income minus net spending. Money moved between your accounts is not income or spending.'));
  }

  // --- the drill-down, open in place (q3) -----------------------------------------------------------------------
  function drill(anchor, cat, month, slot) {
    const box = slot || (anchor.closest && anchor.closest('.rp-hm')).querySelector(`#d${cat.category_id}`);
    if (!box) return;
    const isOpen = box.dataset.open === month;
    box.replaceChildren();
    delete box.dataset.open;
    if (isOpen) {
      if (anchor.setAttribute) anchor.setAttribute('aria-expanded', 'false');
      return;
    }
    box.dataset.open = month;
    if (anchor.setAttribute) anchor.setAttribute('aria-expanded', 'true');
    box.append(h('p', {class: 'rp-note'}, 'Loading…'));
    api('/api/reports/activity', {month, category_id: cat.category_id}).then((d) => {
      if (box.dataset.open !== month) return;
      fill(box, activityPanel(d, cat));
    }).catch((e) => fill(box, h('p', {class: 'rp-note bad'}, `${e.message}. Nothing was changed.`)));
  }

  function activityPanel(d, cat) {
    return [
      h('div', {class: 'rp-dh'}, `${monthText(d.month)} · ${cat.category}`),
      h('div', {class: 'rp-gnr'},
        h('div', {class: 'rp-gn'}, h('span', {}, 'Gross'), h('b', {class: 'v'}, money2(d.gross))),
        h('div', {class: 'rp-gn'}, h('span', {}, 'Refunds'), h('b', {class: 'v'}, d.refunds ? signedSpend(d.refunds) : money2(0))),
        h('div', {class: 'rp-gn net'}, h('span', {}, 'Net'), h('b', {class: 'v'}, money2(d.net)))),
      d.rows.length ? h('div', {class: 'rp-tx'}, d.rows.map((r) => h('div', {class: 'rp-txr'},
        h('span', {}, r.label, h('span', {class: 'rp-d'}, fmtDate(r.date))),
        h('span', {class: 'amt v'}, signedSpend(r.amount))))) : h('p', {class: 'rp-note'}, 'No transactions in this month.'),
      h('div', {class: 'rp-dfoot'}, h('span', {class: 'rp-note'}, plural(d.count, 'transaction')),
        lnk(`#/transactions?category=${encodeURIComponent(cat.category)}&month=${d.month}`, 'Open in Transactions')),
    ];
  }

  // --- Cash flow (B): the Sankey on a desktop, labelled bars on a phone ------------------------------------------
  function drawCashflow(d, month) {
    if (!d.money_in && !d.money_out) {
      const empty = h('section', {class: 'card'}, h('h3', {}, h('span', {class: 'ttl'}, 'Money flow')),
        d.moves.count ? msgBox('No money in or out', 'Transfers are listed separately.')
          : msgBox(`Nothing moved in ${periodText(d)}`, 'Reports fill in after the first sync or a CSV import.'));
      return d.moves.count ? [empty, movesCard(d)] : [empty];
    }
    const out = [];
    const chips = h('div', {class: 'rp-chips'},
      pill('nt sm', null, `${money2(d.money_out)} out`,
        d.money_in > 0 ? ` · ${pct0((d.money_out / d.money_in) * 100)} of money in` : ''),
      d.short ? pill('bad sm', null, `Short by ${money2(-d.remaining)}`)
        : pill('', null, `${money2(d.remaining)} remaining`,
          d.remaining_share == null ? '' : ` · ${pct1(d.remaining_share)} of income`));
    out.push(h('section', {class: 'card rp-flow'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.acc}}, glyph('swap')),
        h('span', {class: 'ttl'}, 'Money flow'), h('small', {}, `${periodText(d)} · income to spending groups`),
        info(['Every bar is sized by its share of the flow; a group’s % is its share of money out. Income reversals are money out, not spending.',
          'A purchase refund reduces its own category. If a category’s refunds beat its spending, it appears here as its own source, “Refunds over spending · category”. Tax refunds stay in Interest and tax refunds.'], '', 'the cash flow chart')),
      chips,
      sankey(d),
      barsPhone(d)));
    out.push(movesCard(d));
    return out;
  }

  // A Cash flow row opens Transactions on that row's own filter and the report's own window: the month, the last N days,
  // From/To, or (all time) the dates the report read. A spending group is its positive categories (the ones the report
  // sums), an income source is `?source=` (income rows only), and a refunds-over source is its one category, so the
  // count and total Transactions shows are the row's own.
  function txHref(d, pick) {
    const q = new URLSearchParams();
    (pick.categories || []).forEach((c) => q.append('category', c));
    if (pick.source) q.set('source', pick.source);
    q.set('kind', pick.source ? 'income' : 'spend');
    const w = windowOf();
    if (w.kind === 'month') q.set('month', w.month);
    else if (w.kind === 'days') q.set('since', w.since);
    else { q.set('since', d.period.start); q.set('until', d.period.end); }
    return `#/transactions?${q.toString()}`;
  }

  function flowSources(d) {
    const rows = d.income.sources.filter((s) => s.amount > 0)
      .map((s) => ({label: s.label, amount: s.amount, rgb: RGB.ok, href: txHref(d, {source: s.source})}));
    d.refunds_over.forEach((r) => rows.push({label: r.label, amount: r.amount, rgb: RGB.ok, href: txHref(d, {categories: [r.category]})}));
    return rows;
  }

  function flowSinks(d) {
    const rows = d.groups.map((g) => ({label: g.group, amount: g.net, rgb: RGB_OF(g.rgb, RGB.acc), share: g.share,
      href: txHref(d, {categories: g.categories})}));
    (d.income_reversals || []).forEach((s) => rows.push({...s, rgb: RGB.bad}));
    return rows;
  }

  function sankey(d) {
    const W = chartW(), H = Math.max(400, Math.min(540, Math.round(W * 0.52))), TOP = 56, BOT = 44, GAP = 4, SGAP = 16, BAR = 14;
    const sources = flowSources(d);
    if (d.short) sources.push({label: 'From the balance', amount: -d.remaining, rgb: RGB.bad});  // not income: the cushion
    const sinks = flowSinks(d);
    if (d.remaining > 0) sinks.push({label: 'Remaining after spending', amount: d.remaining, rgb: RGB.ok});
    if (!sources.length || !sinks.length) return msgBox('No flow to draw', 'There is nothing in or out for this period.');
    // The two sides balance once a short period adds the amount drawn from the balance as a source.
    const flow = d.short ? d.money_out : d.money_in;
    const avail = H - TOP - BOT;
    const shareOfFlow = (amount) => amount / flow;
    // Every label is measured in the card's own font and cut to its gutter, so no label can leave the chart; the bars
    // list and the aria-label keep the whole text. The 1.04 covers a font that swapped in after the first measure.
    const measure = document.createElement('canvas').getContext('2d');
    const textW = (s, px, weight) => {
      if (!measure) return s.length * px * 0.64;
      measure.font = `${weight} ${px}px Inter, system-ui, -apple-system, sans-serif`;
      return measure.measureText(s).width * 1.04;
    };
    const fitted = (s, px, weight, room) => {
      let out = s;
      while (out.length > 4 && textW(out, px, weight) > room) out = `${out.slice(0, out.length - 2).trimEnd()}…`;
      return out;
    };
    const leftRoom = Math.round(W * 0.34) - 12;            // the label column may take 17%..34% of the chart
    const srcText = sources.map((s) => fitted(s.label, 13.5, 600, leftRoom));
    const xL = Math.round(Math.max(W * 0.17, Math.max(0, ...srcText.map((t) => textW(t, 13.5, 600))) + 12));
    const xLb = xL + 10, xLr = xLb + BAR + 1;              // the bar, then its ribbons
    const amountText = (n) => `${money2(n.amount)}${n.share != null ? ` · ${pct0(n.share)}` : ''}`;
    const xM = Math.round(W * 0.48), xMr = xM + 16;
    const rightRoom = W - 26 - xMr - BAR;                  // the widest a right label may be if its bar starts early
    const sinkText = sinks.map((n) => fitted(n.label, 13.5, 600, rightRoom));
    const rightNeed = Math.max(0, ...sinks.map((n, i) => Math.max(
      textW(sinkText[i], 13.5, 600), textW(amountText(n), 13, 400)))) + 12;
    const xR = Math.round(Math.min(W * 0.79, W - 8 - rightNeed - BAR));
    const xRl = xR + BAR + 6;
    const color = (rgb) => `rgb(${rgb})`;
    const ribbon = (x1, y1, h1, x2, y2, h2, rgb, opacity) => {
      const mx = (x1 + x2) / 2;
      return sv('path', {d: `M${x1},${y1} C${mx},${y1} ${mx},${y2} ${x2},${y2} `
        + `L${x2},${y2 + h2} C${mx},${y2 + h2} ${mx},${y1 + h1} ${x1},${y1 + h1} Z`,
        fill: color(rgb), 'fill-opacity': opacity});
    };
    // left: the sources (income, refunds over spending, and a short month's balance), stacked with gaps
    const leftAvail = avail - GAP * Math.max(0, sources.length - 1);
    let y = TOP;
    const left = sources.map((s, i) => {
      const n = {...s, drawn: srcText[i], y, h: Math.max(4, leftAvail * shareOfFlow(s.amount))};
      y += n.h + GAP;
      return n;
    });
    // right: the targets are spaced apart (SGAP), each one's height its share of the same flow; the middle bar stays
    // whole, so every ribbon fans out from its slice of it to a bar of its own and the chart reads as a fork
    const rightAvail = avail - SGAP * Math.max(0, sinks.length - 1);
    let cy = TOP;
    const right = sinks.map((s, i) => {
      const n = {...s, drawn: sinkText[i], y: cy, h: Math.max(2, rightAvail * shareOfFlow(s.amount)), mh: avail * shareOfFlow(s.amount)};
      cy += n.h + SGAP;
      return n;
    });
    let cursor = TOP;
    const leftRibbons = left.map((n) => {
      const h2 = avail * shareOfFlow(n.amount);
      const r = ribbon(xLr, n.y, n.h, xM, cursor, h2, n.rgb, 0.26);
      cursor += h2;
      return r;
    });
    cursor = TOP;
    const rightRibbons = right.map((n) => {
      const r = ribbon(xMr, cursor, n.mh, xR, n.y, n.h, n.rgb, 0.22);
      cursor += n.mh;
      return r;
    });
    // A label is a name, and its amount one line under it only when the bar has the room for both: each line is 16px
    // tall and the amount sits on an 18px pitch, so a two-line label takes 34px of the bar. A shorter bar keeps its name
    // only (the amount stays in the bar's <title>, and the whole text in the chart's aria-label). Labels in a column are
    // pushed down as far as needed to keep a clear line between them, and one that cannot fit in the chart is dropped.
    // (B2 follow-up: a 24-30px bar's amount line used to land on the next bar's name at 1024.)
    const LINE_H = 16, PITCH = 18, CLEAR = 1;   // 16px is what 13.5px / 13px type measures as a line box here
    const labelColumn = (nodes, x, anchor, amountOf) => {
      const shown = nodes.filter((n) => n.h >= 13);
      const tops = shown.map((n) => n.y + Math.min(n.h / 2 + 5, n.h - 2) - LINE_H);   // where the name would sit
      const out = [];
      let floor = -Infinity;                     // the bottom of the last line drawn in this column
      shown.forEach((n, i) => {
        const top = Math.max(tops[i], floor + CLEAR);
        if (top + LINE_H > H - 1) return;        // no room left: the bar's <title> keeps the label
        const name = sv('text', {x, y: top + 13, class: 'rp-sk-name', 'text-anchor': anchor}, n.drawn,
          n.drawn === n.label ? null : sv('title', {}, n.label));
        out.push(n.href ? sv('a', {href: n.href, class: 'rp-sk-lk', tabindex: '-1', 'aria-hidden': 'true'}, name) : name);
        floor = top + LINE_H;
        const at = top + PITCH;
        const next = i + 1 < shown.length ? Math.max(tops[i + 1], floor + CLEAR) : Infinity;
        if (at + LINE_H + CLEAR > next || at + LINE_H > H - 1) return;   // no clear line before the next name
        out.push(sv('text', {x, y: at + 13, class: 'rp-sk-amt', 'text-anchor': anchor}, amountOf(n)));
        floor = at + LINE_H;
      });
      return out;
    };
    const bar = (x, n) => {
      const rect = sv('rect', {x, y: n.y, width: BAR, height: Math.max(2, n.h), rx: 4, fill: color(n.rgb)},
        sv('title', {}, `${n.label}: ${money2(n.amount)}${n.share != null ? ` (${pct0(n.share)} of money out)` : ''}`));
      return n.href ? sv('a', {href: n.href, class: 'rp-sk-a', 'aria-label': `${n.label}: ${money2(n.amount)}. Open in Transactions`}, rect) : rect;
    };
    return sv('svg', {class: 'rp-svg', viewBox: `0 0 ${W} ${H}`, role: 'img',
      'aria-label': `Where the money in went, ${periodText(d)}: ${sources.map((s) => s.label).join(', ')}; `
        + `money out to ${sinks.map((s) => s.label).join(', ')}`},
      ...leftRibbons, ...rightRibbons,
      ...left.map((n) => bar(xLb, n)),
      sv('rect', {x: xM, y: TOP, width: 16, height: avail, rx: 4, fill: color(RGB.grey)}),
      sv('text', {x: xM + 8, y: TOP - 30, class: 'rp-sk-cap', 'text-anchor': 'middle'}, d.short ? 'Money out' : 'Money in'),
      sv('text', {x: xM + 8, y: TOP - 8, class: 'rp-sk-big', 'text-anchor': 'middle'}, money2(flow)),
      ...right.map((n) => bar(xR, n)),
      ...labelColumn(left, xL, 'end', (n) => money2(n.amount)),
      ...labelColumn(right, xRl, 'start', amountText));
  }

  function barsPhone(d) {
    const sources = flowSources(d);
    const sinks = flowSinks(d);
    const peak = Math.max(d.money_in, d.money_out) || 1;   // never a zero divisor; a $0.12 window still fills its track
    const row = (label, amount, rgb, extra, href) => h(href ? 'a' : 'div', {class: 'rp-fr', href},
      h('div', {class: 'rp-fl'}, h('i', {class: 'rp-sw', style: {background: `rgb(${rgb})`}}), h('b', {}, label),
        h('span', {class: 'rp-fa'}, `${money2(amount)}${extra || ''}`)),
      h('div', {class: 'rp-track'}, h('i', {style: {width: `${Math.min(100, (amount / peak) * 100).toFixed(1)}%`, background: `rgb(${rgb})`}})));
    return h('div', {class: 'rp-bars'},
      h('div', {class: 'rp-flh'}, h('b', {}, 'Money in'), h('span', {}, money2(d.money_in))),
      sources.map((s) => row(s.label, s.amount, s.rgb, null, s.href)),
      d.short ? h('div', {class: 'rp-flh bal'}, h('b', {}, 'From the balance'),
        h('span', {}, `${money2(-d.remaining)} · not income`)) : null,
      h('div', {class: 'rp-flh'}, h('b', {}, 'Money out'),
        h('span', {}, `${money2(d.money_out)}${sinks.length ? ' · share of money out' : ''}`)),
      sinks.map((s) => row(s.label, s.amount, s.rgb, s.share != null ? ` · ${s.share >= 1 ? pct0(s.share) : s.share > 0 ? '<1%' : '0%'}` : '', s.href)),
      d.short ? null : h('div', {class: 'rp-rem'},
        h('b', {}, 'Remaining after spending'), h('span', {class: 'v'}, money2(d.remaining)),
        d.remaining_share == null ? null : h('small', {}, `${pct1(d.remaining_share)} of income`)));
  }

  function movesCard(d) {
    const rows = d.moves.rows.slice(-10);         // newest 10: moves.rows is the newest 50, oldest first
    const shown = d.moves.total;
    return h('section', {class: 'card rp-moves'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.grey}}, glyph('swap')), h('span', {class: 'ttl'}, 'Moved between your accounts'),
        h('small', {}, 'not drawn')),
      rows.length ? rows.map((m) => h('div', {class: 'li'},
        h('span', {class: 'grow'}, h('b', {}, m.label), h('span', {}, fmtDate(m.date))),
        h('span', {class: 'amt v'}, money2(m.amount)))) : h('p', {class: 'rp-note'}, 'No transfers or card payments in this period.'),
      d.moves.rows.length ? h('div', {class: 'rp-tot'}, h('span', {}, plural(d.moves.count, 'move')), h('b', {class: 'v'}, money2(shown))) : null,
      d.moves.count > rows.length ? h('p', {class: 'rp-note'}, `${plural(d.moves.count - rows.length, 'more move')} in Transactions.`) : null);
  }

  // --- Forecast (A): the balance line, the accounts, the ask-first paycheck card ----------------------------------
  function drawForecast(d, refreshInflows, inflowsOpen = false) {
    const out = [];
    out.push(accountsCard(d));
    const k = d.expected;
    const waiting = d.paychecks.detected.filter((s) => s.answer == null);
    const incomeNote = waiting.length === 1 ? 'Paycheck needs confirmation' : 'Paychecks need confirmation';
    const availWhen = fmtDate(d.available_date);
    // "Available Mar 30, 2027": a date that shows its year is longer than a one-line KPI title in the four-column
    // grid at any width, and it can be any day of the window. reports.js marks the row from the rendered date, so
    // reports.css gives every date string the phone's two-line strip instead of tuning a width band to one date.
    const availYear = /\d{4}/.test(availWhen);
    out.push(h('div', {class: `rp-kpis${availYear ? ' rp-year' : ''}`},
      kpi('Expected in', money(k.in), RGB.ok, 'Paychecks and planned inflows for these accounts in this window.',
        waiting.length ? h('p', {class: 'rp-note'}, incomeNote) : null),
      kpi('Expected out', money(k.out), RGB.bad, 'bills and typical everyday spending'),
      kpi('Net', `${k.net < 0 ? '' : '+'}${money(k.net)}`, k.net < 0 ? RGB.bad : RGB.ok, k.net < 0 ? 'more out than in' : 'to the good'),
      kpi('Available', money(d.available), RGB.acc,
        `expected balance ${money(d.lowest.balance)} on ${fmtDate(d.lowest.date)}`, null, availWhen)));
    if (waiting.length) out.push(h('div', {class: 'rp-askwrap'}, waiting.map((src) => askCard(src, d.paychecks.versions))));
    const excluded = d.paychecks.excluded_by_account || [];
    if (excluded.length) out.push(h('section', {class: 'card rp-warn'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.warn}}, glyph('alert')), h('span', {class: 'ttl'}, 'Added, but not in this line')),
      excluded.map((s) => h('div', {class: 'li'},
        h('span', {class: 'grow'}, h('b', {}, s.label), h('span', {}, `pays into ${s.account_name || s.account_id}, which is not ticked above`)),
        h('span', {class: 'amt v'}, money2(s.amount)))),
      h('p', {class: 'rp-note'}, 'Tick that account above, or leave the paycheck out. Until then it is not counted.')));
    out.push(chartCard(d));
    if (HOOKS.forecastInflows) out.push(HOOKS.forecastInflows(d, refreshInflows, inflowsOpen));
    out.push(h('div', {class: 'rp-lists'},
      inflowCard(d), billsCard(d)));
    const notes = d.warnings.filter((w) => !w.startsWith('possible paycheck:'));
    if (notes.length) out.push(h('section', {class: 'card rp-warn'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.warn}}, glyph('alert')), h('span', {class: 'ttl'}, 'What to know')),
      notes.map((w) => h('p', {class: 'rp-note'}, w))));
    return out;
  }

  function kpi(title, value, rgb, foot, extra, when) {
    return heroCard(title, 'dollar', rgb, h('div', {class: 'big v md'}, value), foot, extra, when);
  }

  // The accounts are real checkboxes: a tick in a box, one row each, never a coloured pill.
  function accountsCard(d) {
    const o = d.account_options;
    const rows = o.accounts.map((a) => {
      const box = h('input', {type: 'checkbox', checked: a.ticked,
        onchange: () => saveAccounts(d, o.accounts.map((x) => (x.account_id === a.account_id ? {...x, ticked: box.checked} : x)))});
      return h('label', {class: 'vx-row'}, box, h('span', {class: 'vx-bx', 'aria-hidden': 'true'}, icon('check')),
        h('span', {class: 'vx-nm'}, a.name || a.account_id));
    });
    return h('section', {class: 'card rp-acc'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.acc}}, glyph('landmark')),
        h('span', {class: 'ttl'}, 'Accounts in this line'),
        info('Uses the bank’s available balance. Loans and investments are left out. A euro account gets its own line and is never added to dollars.', '', 'the accounts')),
      rows.length ? h('div', {class: 'vx-rows', role: 'group', 'aria-label': 'Accounts in the line'}, rows)
        : h('p', {class: 'rp-note'}, 'No cash account reports an available balance yet.'));
  }

  function saveAccounts(d, accounts) {
    if (REP.busy) return;
    REP.busy = true;
    post('/api/settings', {reports_forecast_accounts: accounts.filter((a) => a.ticked).map((a) => a.account_id)})
      .then(() => { toast('Forecast accounts saved'); route({keepToast: true}); })
      .catch((e) => toast(e.message))
      .finally(() => { REP.busy = false; });
  }

  function askCard(src, versions) {
    return h('section', {class: 'card rp-ask', dataset: {paycheck: src.key}},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.warn}}, glyph('card')), h('span', {class: 'ttl'}, 'Possible paycheck found'),
        info('One answer per paycheck source. You can change it later.', '', 'the paycheck question')),
      h('p', {class: 'rp-q'}, h('b', {}, src.label), ` pays about ${money2(src.amount)} ${src.cadence_label} `,
        `(last: ${fmtDate(src.last_date)}) into ${src.account_name || src.account_id}. It is not in the line until you add it.`),
      h('div', {class: 'rp-btns'},
        h('button', {class: 'btn sm', type: 'button', onclick: () => answerPaycheck(src, 'add', versions)}, 'Add to the line'),
        h('button', {class: 'btn sm ghost', type: 'button', onclick: () => answerPaycheck(src, 'omit', versions)}, 'Leave it out')));
  }

  function answerPaycheck(src, answer, before) {
    if (REP.busy) return;
    REP.busy = true;
    // Merge into the saved map instead of rebuilding it from the sources detected now: an answer already saved for a
    // source that is not detected this month (or another currency's) must survive the tap (reviewer round 1, security L3).
    api('/api/settings').then((st) => {
      const previous = st.reports_paychecks;
      const overrides = st.reports_paycheck_overrides;
      const latest = st.reports_paycheck_versions;
      if (previous[src.key] !== undefined || overrides[src.key] !== undefined
          || (before.sources[src.key] ?? before.floor) !== (latest.sources[src.key] ?? latest.floor)) {
        throw new Error('This paycheck source changed. Reload Forecast before trying again.');
      }
      return post('/api/settings', {reports_paychecks: {...previous, [src.key]: answer},
        settings_snapshot: {reports_paychecks: previous, reports_paycheck_overrides: overrides, reports_paycheck_versions: latest}});
    }).then(() => { toast(answer === 'add' ? 'Added to the line' : 'Left out'); route({keepToast: true}); })
      .catch((e) => toast(e.message))
      .finally(() => { REP.busy = false; });
  }

  function endRow(label, value, rgb) {
    return h('div', {class: 'rp-er'}, h('i', {style: {background: `rgb(${rgb})`}}),
      h('b', {}, label, h('small', {}, `Balance on ${fmtDate(value.date)}`)), h('span', {class: 'v'}, money2(value.balance)));
  }

  function chartCard(d) {
    const phone = innerWidth < 1024;
    const lines = d.lines;
    const low = d.lowest;
    const hasIn = d.events.some((e) => e.amount > 0 && e.kind !== 'planned_inflow');
    const hasPlanned = d.events.some((e) => e.kind === 'planned_inflow'), hasOut = d.events.some((e) => e.amount < 0);
    const hzRange = `${fmtDate(d.horizon.start)}${d.horizon.days > 1 ? `–${fmtDate(d.horizon.end)}` : ''}`;
    const hzYear = /\d{4}/.test(hzRange);     // a range that crosses the year is longer than a phone's (or a narrow desktop card's) one-line title
    const box = h('section', {class: 'card rp-chart'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.acc}}, glyph('linechart')),
        // The separator and the range are separate spans: a cross-year range (reports.js sets .rp-year) takes its own
        // line, whole, instead of an ellipsis, at every width where it would not fit on one line.
        h('span', {class: `ttl rp-hz${hzYear ? ' rp-year' : ''}`},
          `Next ${plural(d.horizon.days, 'day')}`,
          h('span', {class: 'rp-hzsep'}, ' · '),
          h('span', {class: 'rp-hzr'}, hzRange)),
        h('small', {}, 'projected, chosen accounts'),
        info('A lower and a higher everyday-spending case. Bills, paychecks and planned inflows are the same in both.', '', 'the balance line')),
      h('div', {class: 'rp-leg'},
        h('span', {}, h('i', {class: 'dash'}), 'Projected'),
        h('span', {}, h('i', {class: 'band'}), 'Lower to higher everyday spending'),
        hasIn ? h('span', {}, h('i', {class: 'dot in'}), 'Paycheck') : null,
        hasPlanned ? h('span', {}, h('i', {class: 'dot in planned'}), 'Planned inflow') : null,
        hasOut ? h('span', {}, h('i', {class: 'dot out'}), 'Bill') : null),
      forecastLine(d, phone),
      h('div', {class: 'rp-ends'},
        endRow(lines.lower.label, {date: d.horizon.end, balance: lines.lower.end}, RGB.acc),
        endRow(lines.higher.label, {date: d.horizon.end, balance: lines.higher.end}, RGB.acc)));
    const stale = d.opening.stale;
    if (stale) box.insertBefore(h('p', {class: 'rp-note warn'}, d.opening.as_of ? `The opening balance includes an amount from ${fmtDate(d.opening.as_of)} (${plural(d.opening.stale_days, 'day')} ago).` : 'The opening balance includes an amount with an unknown observation date.'), box.querySelector('.rp-leg'));
    return box;
  }

  function forecastLine(d, phone) {
    const W = chartW(), H = phone ? 300 : 316, R = 12, T = 18, B = phone ? 66 : 62;
    const lines = d.lines;
    const all = [...lines.lower.points, ...lines.expected.points, ...lines.higher.points].map((p) => p.balance);
    let min = Math.min(...all), max = Math.max(...all);
    const pad = Math.max(50, (max - min) * 0.12);
    min -= pad; max += pad;
    const span = max - min;
    // A large planned deposit must not create thousands of grid lines at $1,000 intervals.
    const base = span > 4000 ? 1000 : span > 1500 ? 500 : 250;
    const power = 10 ** Math.floor(Math.log10(span / 8));
    const step = Math.max(base, ([1, 2, 5, 10].find((n) => n * power >= span / 8) || 10) * power);
    const L = Math.max(phone ? 40 : 50, span > 10000 ? 8 * Math.max(money(min).length, money(max).length) + 6 : 0);
    const n = lines.expected.points.length;
    const x = (i) => L + (i * (W - L - R)) / Math.max(1, n - 1);
    const yy = (v) => T + ((max - v) * (H - T - B)) / Math.max(1, max - min);
    const path = (pts) => pts.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${yy(p.balance).toFixed(1)}`).join('');
    const exp = lines.expected.points;
    // The band is the area between the two named cases: along the lower line, back along the higher one. It is what the
    // legend "Lower to higher everyday spending" says it is (the projected line is drawn inside it, dashed).
    const band = lines.lower.points.concat([...lines.higher.points].reverse());
    const bandD = band.map((p, i) => `${i ? 'L' : 'M'}${x(i < n ? i : 2 * n - 1 - i).toFixed(1)},${yy(p.balance).toFixed(1)}`).join('') + 'Z';
    const grid = [];
    for (let v = Math.ceil(min / step) * step; v <= max; v += step) {
      grid.push(sv('line', {x1: L, x2: W - R, y1: yy(v).toFixed(1), y2: yy(v).toFixed(1), class: 'rp-gl'}),
        sv('text', {x: 0, y: (yy(v) + 4).toFixed(1), class: 'rp-tick'}, money(v)));
    }
    const dayIndex = (iso) => Math.max(0, Math.min(n - 1, Math.round((new Date(`${iso}T12:00:00`) - new Date(`${d.horizon.start}T12:00:00`)) / 86400000)));
    const dotted = d.events.filter((e) => e.date >= d.horizon.start && e.date <= d.horizon.end
      && (e.kind === 'planned_inflow' || Math.abs(e.amount) >= 1));
    const markers = dotted.map((e) => {
      const i = dayIndex(e.date);
      return sv('circle', {cx: x(i).toFixed(1), cy: yy(exp[i].balance).toFixed(1), r: 3.2, 'data-day': i,
        class: e.kind === 'planned_inflow' ? 'rp-ev in planned' : e.amount > 0 ? 'rp-ev in' : 'rp-ev out'});
    });
    // The lowest expected balance is a yellow dot; what it says ("Expected balance on <date> · <amount>") is in the
    // card that hovering, tapping or stepping onto that day opens (forecasthover.js), never written on the chart.
    const lo = dayIndex(d.lowest.date);
    const svg = sv('svg', {class: 'rp-svg rp-fsvg', viewBox: `0 0 ${W} ${H}`, role: 'img',
      'aria-label': `Projected balance for the next ${d.horizon.days} days: ${lines.lower.label} ends at ${money2(lines.lower.end)}, ${lines.higher.label} ends at ${money2(lines.higher.end)}`},
      ...grid,
      sv('path', {d: bandD, class: 'rp-band'}),
      sv('path', {d: path(lines.lower.points), class: 'rp-line lower'}),
      sv('path', {d: path(lines.higher.points), class: 'rp-line higher'}),
      sv('path', {d: path(exp), class: 'rp-line exp'}),
      ...markers,
      sv('circle', {cx: x(lo).toFixed(1), cy: yy(d.lowest.balance).toFixed(1), r: 3, 'data-day': lo, class: 'rp-ev low'}),
      sv('line', {x1: L, x2: W - R, y1: H - B, y2: H - B, class: 'rp-axis'}),
      sv('text', {x: L + 2, y: H - B + 18, class: 'rp-tick', 'text-anchor': 'start'}, fmtDate(d.horizon.start)),
      ...(n > 1 ? [sv('text', {x: W - R - 2, y: H - B + 18, class: 'rp-tick', 'text-anchor': 'end'}, fmtDate(d.horizon.end))] : []));
    // forecasthover.js: the card for the day under the pointer (returns what goes in the chart's place)
    return HOOKS.forecastHover ? HOOKS.forecastHover(svg, {d, W, x, y: yy, top: T, base: H - B, dayIndex, events: dotted, lowest: lo}) : svg;
  }

  function inflowCard(d) {
    const rows = d.events.filter((e) => e.amount > 0);
    return h('section', {class: 'card'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.ok}}, glyph('arrow-up')),
        h('span', {class: 'ttl'}, 'Expected inflows'), h('small', {}, `${fmtDate(d.horizon.start)}–${fmtDate(d.horizon.end)}`),
        rows.length ? null : info('Nothing expected in.', '', 'expected inflows')),
      rows.length ? rows.map((e) => {
        const planned = e.kind === 'planned_inflow';
        return h('div', {class: planned ? 'li rp-event-planned' : 'li'},
          h('span', {class: 'grow'}, h('b', {}, e.label), h('span', {}, `${fmtDate(e.date)}${planned ? ' · Planned' : ''}`)),
          h('span', {class: 'amt v pos'}, `+${moneyIn(e.currency || d.currency, e.amount, true)}`));
      }) : null,
      h('div', {class: 'rp-tot'}, h('span', {}, plural(rows.length, 'expected deposit')), h('b', {class: 'v'}, money2(d.expected.in))));
  }

  function billsCard(d) {
    const all = d.events.filter((e) => e.amount < 0);
    const rows = all.slice().sort((a, b) => Math.abs(b.amount) - Math.abs(a.amount)).slice(0, 3);
    return h('section', {class: 'card'},
      h('h3', {}, h('span', {class: 'hi', style: {'--rgb': RGB.bad}}, glyph('receipt')),
        h('span', {class: 'ttl'}, 'Biggest upcoming bills'), h('small', {}, `${fmtDate(d.horizon.start)}–${fmtDate(d.horizon.end)}`),
        rows.length ? null : info('No bills expected in the window.', '', 'upcoming bills')),
      rows.length ? rows.map((e) => h('div', {class: 'li'},
        h('span', {class: 'grow'}, h('b', {}, e.label),
          h('span', {}, `${fmtDate(e.date)}${e.overdue ? ' · overdue' : ''}${e.variable ? ' · estimate' : ''}`)),
        h('span', {class: 'amt v'}, signedSpend(e.amount)))) : null,
      h('div', {class: 'rp-tot'}, h('span', {}, `all ${plural(all.length, 'bill')}`), h('b', {class: 'v'}, money2(d.bills_total))));
  }

  RENDER.reports = renderReports;
});
