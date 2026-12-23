/* Which accounts count in the totals (#47): Settings' "Accounts in totals" card and its sheet, the "2 accounts left out"
 * line under a page's figure, and the line over a hidden account's payments on Transactions.
 *
 * GET /api/accounts/visibility answers {accounts: [{id, name, mask, institution, state, ...}], counts}; a state is
 * counted, hidden (the owner's choice) or duplicate (the SimpleFIN / Plaid copy that doesn't count, which only the
 * duplicate review changes). */
(window.HF_EXT = window.HF_EXT || []).push((X) => {
  'use strict';
  const {h, fill, icon, card, api, post, toast, plural, RGB, ia, S, KIND, SUBTYPE, HOOKS, msgBox, openSheet, closeModal, closeBtn} = X;
  let LAST = null;     // the newest answer: a page redrawn has its line at once
  let ASKED = null;    // the request on its way, shared by everything on the page
  let SHOW = false;    // "Change in Settings" was pressed: Settings opens on the card

  function load() {
    if (!ASKED) {
      ASKED = api('/api/accounts/visibility').then((d) => { LAST = d; return d; }).finally(() => { ASKED = null; });
    }
    return ASKED;
  }
  const find = (id) => ((LAST && LAST.accounts) || []).find((a) => a.id === id);
  const hiddenOnes = () => ((LAST && LAST.accounts) || []).filter((a) => a.state === 'hidden');
  const cap = (s) => (s ? s[0].toUpperCase() + s.slice(1) : '');
  const kindOf = (a) => SUBTYPE[a.subtype] || cap(a.subtype) || (KIND[a.kind] && KIND[a.kind].label) || cap(a.kind).replace(/_/g, ' ');
  const about = (a) => [kindOf(a), a.institution].filter(Boolean).join(' · ');
  // a bank's tile; an account added by hand with no bank (a car, a house) has its kind's icon, as on Accounts
  const logo = (a) => (a.institution || !KIND[a.kind] ? ia(a.institution || a.name, 's', null, a.institution_id)
    : X.ibadge(KIND[a.kind].i, KIND[a.kind].c, 's'));
  const nameLine = (a) => h('b', {class: 'nmrow'}, h('span', {class: 'nm', title: a.name}, a.name),
    a.mask ? h('span', {class: 'mk dim'}, `••${a.mask}`) : null);

  function toSettings() {
    SHOW = true;
    closeModal();
    location.hash = '#/settings';
  }

  // ---- Settings: the card -------------------------------------------------------------------------------------------
  function accountRow(a) {
    return h('button', {class: `li actrow${a.state === 'hidden' ? ' actoff' : ''}`, type: 'button', dataset: {account: a.id}, onclick: () => accountSheet(a)},
      logo(a), h('span', {class: 'grow'}, nameLine(a), h('span', {class: 'actsub'}, about(a))), icon('chevr'));
  }

  function duplicateRow(a) {
    const mine = a.pair && a.pair.plaid === a.id ? 'Plaid' : 'SimpleFIN';
    const other = mine === 'Plaid' ? 'SimpleFIN' : 'Plaid';
    const of = a.duplicate_of;
    const why = !of ? 'Another copy of it already counts.'
      : of.hidden ? `${mine} copy. The ${other} one is hidden, so neither counts.` : `${mine} copy. The ${other} one already counts.`;
    return h('div', {class: 'li actrow', dataset: {account: a.id}}, logo(a),
      h('span', {class: 'grow'}, nameLine(a), h('span', {class: 'actsub'}, why)),
      a.pair ? h('button', {class: 'btn sm ghost', type: 'button', 'aria-label': `Review ${a.name}`,
        onclick: () => X.simplefin.openDuplicates([a.pair])}, 'Review') : null);
  }

  const GROUPS = [['hidden', 'Hidden everywhere', 'eye-off', accountRow], ['duplicate', 'Duplicate', 'copy', duplicateRow],
    ['counted', 'Counted', 'check', accountRow]];

  function draw(el, d) {
    const groups = d ? GROUPS.map(([state, title, ic, row]) => {
      const list = d.accounts.filter((a) => a.state === state);
      return list.length ? h('div', {class: 'actgroup', dataset: {state}},
        h('div', {class: 'gh'}, icon(ic), `${title} · ${list.length}`, h('span', {class: 'ln'})), list.map(row)) : null;
    }).filter(Boolean) : null;
    fill(el, h('p', {class: 'sub actlead'}, 'Every account counts in your totals unless you change it here.'),
      !d ? h('p', {class: 'nc bad'}, 'Could not load your accounts. Reload the page to try again.')
        : groups.length ? groups : msgBox('No accounts yet', 'Connect a bank or add an account, and it shows up here.'));
  }

  X.accountTotalsCard = (d) => {
    const body = h('div', {class: 'actbody'});
    const el = card({cls: 'sc actcard', title: 'Accounts in totals', icon: 'wallet', rgb: RGB.ok}, body);
    draw(body, d);
    if (SHOW) {
      SHOW = false;
      el.tabIndex = -1;
      requestAnimationFrame(() => { el.scrollIntoView({block: 'start'}); el.focus({preventScroll: true}); });
    }
    return el;
  };

  // ---- one account's sheet ------------------------------------------------------------------------------------------
  function accountSheet(a) {
    let want = a.state;
    const box = h('div', {class: 'choices sm', role: 'radiogroup', 'aria-label': `${a.name} in your totals`});
    const err = h('p', {class: 'ferr', role: 'alert'});
    const OPTIONS = [['counted', 'Count it', 'In every total and report.'],
      ['hidden', 'Hide everywhere', 'Not in any total, report or agent answer. It keeps syncing. Find its payments with the account filter on Transactions.']];
    const paint = () => box.querySelectorAll('[role=radio]').forEach((b) => {
      const on = b.dataset.want === want;
      b.classList.toggle('on', on);
      b.setAttribute('aria-checked', String(on));
      b.tabIndex = on ? 0 : -1;
    });
    const pick = (value) => { want = value; paint(); };
    fill(box, OPTIONS.map(([value, title, text]) => h('button', {class: 'choice', type: 'button', role: 'radio', dataset: {want: value},
      onclick: () => pick(value)}, h('span', {class: 'rad'}), h('span', {class: 'grow'}, h('b', {}, title), h('span', {}, text)))));
    box.addEventListener('keydown', (e) => {
      if (!['ArrowDown', 'ArrowRight', 'ArrowUp', 'ArrowLeft'].includes(e.key)) return;
      e.preventDefault();
      pick(want === 'hidden' ? 'counted' : 'hidden');   // two choices: either way is the other one
      box.querySelector('[aria-checked=true]').focus();
    });
    paint();
    const save = h('button', {class: 'btn w', type: 'button', onclick: async () => {
      if (want === a.state) { closeModal(); return; }
      save.disabled = true;
      err.textContent = '';
      try {
        LAST = await post('/api/accounts/visibility', {id: a.id, state: want});
      } catch (e) {
        save.disabled = false;
        err.textContent = `Not saved: ${e.message}`;
        return;
      }
      closeModal();
      // the card in place, with the account in view in its new group; then the sidebar's figures and badges
      const body = document.querySelector('#page .actbody');
      if (body) {
        draw(body, LAST);
        const row = [...body.querySelectorAll('button.actrow')].find((el) => el.dataset.account === a.id);
        if (row) row.focus();
      }
      S.debt = null;
      X.loadAccounts().catch(() => {});
      X.loadCounts();
      toast(want === 'hidden' ? [h('b', {}, a.name), ' is hidden from every total.'] : [h('b', {}, a.name), ' counts in your totals again.'],
        [], {timeout: 3500});
    }}, 'Save');
    openSheet([h('div', {class: 'shd'}, logo(a), h('h2', {id: 'sheet-title'}, a.name), closeBtn()),
      h('p', {}, `${about(a)}${a.mask ? ` ••${a.mask}` : ''}`), box, err,
      h('div', {class: 'row'}, save, h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Cancel'))],
    {narrow: true, focus: box.querySelector('[aria-checked=true]')});
  }

  // ---- "2 accounts left out", the last line under a page's figure -----------------------------------------------------
  function leftSheet(section) {
    const left = hiddenOnes();
    const where = section === 'Transactions' ? 'list' : 'number';
    openSheet([h('div', {class: 'shd'}, h('h2', {id: 'sheet-title'}, `Left out of ${section}`), closeBtn()),
      h('p', {}, left.length === 1 ? `This account isn’t in this ${where}.` : `These ${left.length} accounts aren’t in this ${where}.`),
      h('div', {class: 'actleft'}, left.map((a) => h('div', {class: 'li actrow'}, logo(a),
        h('span', {class: 'grow'}, nameLine(a), h('span', {class: 'actsub'}, 'Hidden everywhere'))))),
      h('div', {class: 'row'}, h('button', {class: 'btn w', type: 'button', onclick: toSettings}, 'Change in Settings'),
        h('button', {class: 'btn ghost', type: 'button', onclick: closeModal}, 'Close'))], {narrow: true});
  }

  HOOKS.leftNote = (section) => {
    const el = h('div', {class: 'actout', hidden: true});
    let shown = 0;
    const paint = () => {
      const n = hiddenOnes().length;
      if (n === shown) return;   // the same line: nothing moves
      shown = n;
      el.hidden = !n;
      fill(el, n ? h('button', {class: 'lnk', type: 'button', 'aria-haspopup': 'dialog', onclick: () => leftSheet(section)},
        icon('eye-off'), `${plural(n, 'account')} left out`) : null);
    };
    if (LAST) paint();
    load().then(paint).catch(() => {});   // no answer: no line, the page's own figures are unaffected
    return el;
  };

  // ---- Transactions: a hidden account picked in the filter ------------------------------------------------------------
  const loaded = HOOKS.txLoaded;
  HOOKS.txLoaded = (d) => {
    loaded(d);
    const at = document.querySelector('#page .rgnote');
    if (!at) return;
    const old = document.querySelector('#page .acthid');
    if (old) old.remove();
    const n = (d.hidden_accounts || []).length;
    const out = document.querySelector('#page .txleft');
    if (out) out.classList.toggle('actgone', n > 0);   // "left out" isn't so for the account on screen
    if (!n) return;
    const only = n === X.TX.filters.account.length;
    const text = n === 1 && only ? 'This account is hidden, so these payments aren’t in any total. '
      : only ? 'These accounts are hidden, so these payments aren’t in any total. '
        : `${d.hidden_accounts.map((a) => a.name).join(' and ')} ${n === 1 ? 'is hidden, so its' : 'are hidden, so their'} payments aren’t in any other total. `;
    at.before(h('div', {class: 'acthid', role: 'status'}, icon('eye-off'),
      h('span', {}, text, h('button', {class: 'lnk', type: 'button', onclick: toSettings}, 'Change'))));
  };

  X.accountTotals = {load, find, open: toSettings, name: (id) => (find(id) || {}).name || 'an account', logo};
});
