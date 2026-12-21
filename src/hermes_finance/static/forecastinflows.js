/* Component: Forecast inflow management. Forecast settings only; never writes a transaction. */
(window.HF_EXT = window.HF_EXT || []).push((X) => {
  'use strict';
  const {h, glyph, RGB, fmtDate, moneyIn, api, post, toast, HOOKS} = X;
  const PAY = 'reports_paycheck_overrides';
  const PLANNED = 'reports_planned_inflows';
  const option = (value, text, selected) => h('option', {value, selected}, text);
  const button = (text, cls, onclick, attrs = {}) => h('button', {class: `btn sm ${cls}`, type: 'button', onclick, ...attrs}, text);
  const field = (label, control) => h('div', {class: 'fld'}, h('label', {for: control.id}, label), control);
  const control = (tag, name, attrs, ...kids) => h(tag, {class: 'inp', id: `rp-inflow-${name}`, name, ...attrs}, kids);
  const details = (...text) => text.filter(Boolean).join(' · ');

  HOOKS.forecastInflows = (d, refresh, open) => {
    const accounts = new Map(d.account_options.accounts.map((a) => [a.account_id, a]));
    const sources = d.paychecks.sources || [];
    const available = sources.filter((s) => !s.manual);
    const planned = d.planned_inflows || [];
    const summary = h('summary', {id: 'rp-inflows-summary'}, h('span', {class: 'hi', style: {'--rgb': RGB.ok}}, glyph('arrow-up')),
      h('span', {}, 'Manage inflows'));
    const manager = h('details', {class: 'card rp-inflow-manager', open}, summary);
    let active = null;
    let saving = false;

    const sourceName = (s) => details(s.label, s.account_name || s.account_id);
    const accountName = (a) => a.name || a.account_id;
    const receivingAccount = (item) => accounts.get(item.account_id)?.name || 'Unavailable account';
    const planName = (item) => `${item.label}, ${fmtDate(item.date)}, ${receivingAccount(item)}`;
    const planActionId = (item, action) => `rp-plan-${action}-${item.id}`;
    const formattedAmount = (item, amount) => moneyIn(item.currency || d.currency, amount, true);
    function payStatus(s) {
      if (!accounts.get(s.account_id)?.ticked) return 'Account not in this line';
      if (!s.detected) return 'Not enough history to project';
      return null;
    }
    function planStatus(item) {
      if (item.currency !== d.currency) return 'Different currency; not in this line';
      if (!accounts.get(item.account_id)?.ticked) return 'Account not in this line';
      if (item.date < d.horizon.start || item.date > d.horizon.end) return 'Outside this window';
      return null;
    }
    function savedRow(label, note, action) {
      return h('li', {}, h('div', {class: 'rp-inflow-row-copy'}, h('b', {}, label), h('span', {}, note)), action);
    }
    function datedAmount(item, value) {
      return [h('span', {class: 'rp-inflow-figure'}, formattedAmount(item, value.amount)), ' · ',
        h('time', {datetime: value.date}, fmtDate(value.date))];
    }
    function comparison(item, actual) {
      return h('dl', {class: 'rp-inflow-comparison'},
        h('div', {}, h('dt', {}, 'Expected'), h('dd', {}, datedAmount(item, item))),
        actual ? h('div', {}, h('dt', {}, 'Actual'), h('dd', {}, datedAmount(item, actual),
          actual.label ? h('span', {class: 'rp-inflow-deposit-label'}, actual.label) : null)) : null);
    }
    function planRow(item) {
      const slot = h('div', {class: 'rp-plan-row-editor'});
      const linked = Boolean(item.matched_transaction_id);
      const action = linked ? 'unmatch' : 'match';
      return h('li', {class: 'rp-plan-row'},
        h('div', {class: 'rp-inflow-row-copy'}, h('b', {}, item.label),
          h('span', {}, details(receivingAccount(item), linked ? null : planStatus(item))),
          linked ? h('span', {class: 'rp-plan-state'}, item.match ? 'Received' : 'Needs review · Deposit unavailable') : null),
        h('div', {class: 'rp-plan-row-actions'},
          button(linked ? 'Unmatch' : 'Match', 'ghost', (e) => editMatch(item, slot, e.currentTarget),
            {id: planActionId(item, action), 'aria-label': `${linked ? 'Unmatch' : 'Match'} ${planName(item)}`}),
          button('Edit', 'ghost rp-plan-edit', (e) => editPlan(item, e.currentTarget, slot),
            {id: planActionId(item, 'edit'), 'aria-label': `Edit ${planName(item)}`})),
        comparison(item, item.match), slot);
    }

    const paySlot = h('div');
    const planSlot = h('div');
    const savedSources = sources.filter((s) => s.manual);
    const payAdd = available.length ? button('Add paycheck source', 'ghost rp-pay-add', (e) => editPay(null, e.currentTarget),
      {id: 'rp-pay-add'}) : null;
    const planAdd = accounts.size ? button('Add planned inflow', 'ghost rp-plan-add', (e) => editPlan(null, e.currentTarget),
      {id: 'rp-plan-add'}) : null;
    manager.append(h('div', {class: 'rp-inflow-body'},
      h('p', {class: 'rp-inflow-note'}, 'These changes only affect Forecast; they don’t add or edit transactions.'),
      h('div', {class: 'rp-inflow-grid'},
        h('section', {'aria-labelledby': 'rp-pay-title'},
          h('h3', {id: 'rp-pay-title'}, 'Paycheck sources'),
          savedSources.length ? h('ul', {class: 'rp-inflow-rows'}, savedSources.map((s) => savedRow(s.label,
            details(s.account_name || s.account_id, s.exclude_outliers ? 'Outliers excluded' : 'Outliers included', payStatus(s)),
            button('Edit', 'ghost rp-pay-edit', (e) => editPay(s, e.currentTarget), {'aria-label': `Edit paycheck from ${sourceName(s)}`})))) : null,
          paySlot, payAdd,
          !payAdd && !savedSources.length ? h('p', {class: 'rp-inflow-note'}, 'No recent deposit sources to choose from.') : null),
        h('section', {'aria-labelledby': 'rp-plan-title'},
          h('h3', {id: 'rp-plan-title'}, 'Planned inflows'),
          planned.length ? h('ul', {class: 'rp-inflow-rows'}, planned.map(planRow)) : null,
          planSlot, planAdd,
          !planAdd && !planned.length ? h('p', {class: 'rp-inflow-note'}, 'No cash account is available.') : null))));
    return manager;

    function editor(slot, origin, opts) {
      if (saving) return;
      if (active) active.close();
      const error = h('p', {class: 'rp-inflow-error', id: 'rp-inflow-error', role: 'alert'});
      let invalid = null;
      function clearError() {
        error.textContent = '';
        invalid?.removeAttribute('aria-invalid');
        invalid?.removeAttribute('aria-describedby');
        invalid = null;
      }
      function showError(text, input) {
        clearError();
        error.textContent = text;
        if (!input) return;
        invalid = input;
        input.setAttribute('aria-invalid', 'true');
        input.setAttribute('aria-describedby', error.id);
      }
      const close = () => { form.remove(); active = null; origin.hidden = false; };
      const cancel = () => { close(); origin.focus(); };
      const save = h('button', {class: 'btn sm', type: 'submit', disabled: opts.ready ? !opts.ready() : false}, opts.saveLabel);
      const heading = h('h4', {id: 'rp-inflow-form-title', tabindex: -1}, opts.title);
      const remove = opts.remove ? button(opts.removeLabel, `danger ${opts.removeClass}`, () => send(opts.remove, opts.removed)) : null;
      const form = h('form', {class: `rp-inflow-form ${opts.className}`, 'aria-labelledby': heading.id,
        oninput: clearError, onsubmit: (e) => {
          e.preventDefault();
          if (opts.ready && !opts.ready()) return;
          const problem = opts.validate?.();
          if (problem) { showError(...problem); problem[1].focus(); return; }
          send(opts.save(), opts.saved);
        }}, heading, opts.fields,
      error, h('div', {class: 'rp-inflow-actions'}, save, button('Cancel', 'ghost', cancel), remove));
      form.addEventListener('invalid', (e) => {
        if (invalid && !invalid.validity.valid) return;
        showError(e.target.validationMessage, e.target);
      }, true);
      origin.hidden = true;
      slot.append(form);
      active = {close};
      (opts.focus || heading).focus();
      return {form, syncSave: () => { save.disabled = !opts.ready(); }};

      async function send(update, message) {
        if (saving) return;
        saving = true;
        const trigger = document.activeElement;
        clearError();
        form.setAttribute('aria-busy', 'true');
        const controls = Array.from(form.elements).filter((el) => !el.disabled);
        controls.forEach((el) => { el.disabled = true; });
        try {
          // A currency/window can hide some entries. Merge into the latest complete setting, never the visible subset.
          const settings = await api('/api/settings');
          const current = settings[opts.setting];
          const snapshot = {[opts.setting]: current};
          if (opts.setting === PAY) {
            snapshot.reports_paychecks = settings.reports_paychecks;
            snapshot.reports_paycheck_versions = settings.reports_paycheck_versions;
          }
          await post('/api/settings', {[opts.setting]: update(current, settings), settings_snapshot: snapshot});
          toast(message);
          await refresh(opts.returnId);
        } catch (e) {
          showError(e.message || 'Couldn’t save. Try again.');
        } finally {
          saving = false;
          form.removeAttribute('aria-busy');
          controls.forEach((el) => { el.disabled = false; });
          if (form.isConnected && form.contains(trigger)) trigger.focus();
        }
      }
    }

    function editPay(source, origin) {
      const merchant = source ? null : control('select', 'source', {required: true},
        option('', 'Choose a merchant and account'), available.map((s) => option(s.key, sourceName(s))));
      const outliers = h('input', {type: 'checkbox', name: 'exclude_outliers', checked: source?.exclude_outliers ?? true});
      function requireCurrentSource(id, previous, settings) {
        const rendered = source || available.find((s) => s.key === id);
        const before = d.paychecks.versions, latest = settings.reports_paycheck_versions;
        if (!rendered || previous[id] !== source?.exclude_outliers
            || (settings.reports_paychecks[id] ?? null) !== rendered.saved_answer
            || (before.sources[id] ?? before.floor) !== (latest.sources[id] ?? latest.floor)) {
          throw new Error('This paycheck source changed. Reload Forecast before trying again.');
        }
      }
      editor(paySlot, origin, {title: source ? `Edit ${source.label}` : 'Add paycheck source', setting: PAY,
        className: 'rp-pay-form', returnId: 'rp-pay-add', focus: merchant || outliers,
        fields: [merchant ? field('Merchant and account', merchant)
          : h('p', {class: 'rp-inflow-note'}, source.account_name || source.account_id),
          h('label', {class: 'rp-inflow-check'}, outliers, 'Exclude outliers (like bonuses)')],
        saveLabel: 'Save source', saved: 'Paycheck source saved', save: () => {
          const id = source ? source.key : merchant.value, value = outliers.checked;
          return (prev, settings) => {
            requireCurrentSource(id, prev, settings);
            return {...prev, [id]: value};
          };
        },
        removeClass: 'rp-pay-remove', removeLabel: 'Remove source', removed: 'Paycheck source removed',
        remove: source ? (prev, settings) => {
          requireCurrentSource(source.key, prev, settings);
          const remaining = {...prev};
          delete remaining[source.key];
          return remaining;
        } : null});
    }

    function editPlan(item, origin, slot = planSlot) {
      const label = control('input', 'label', {required: true, maxlength: 120, value: item?.label});
      const date = control('input', 'date', {type: 'date', required: true, value: item?.date || d.today,
        min: item?.date < d.today ? null : d.today});
      const amount = control('input', 'amount', {type: 'number', required: true, inputmode: 'decimal', min: 0.01,
        max: 999999999.99, step: 0.01, value: item?.amount});
      const account = control('select', 'account_id', {required: true, disabled: Boolean(item?.matched_transaction_id)},
        option('', 'Choose an account'),
        item && !accounts.has(item.account_id) ? option(item.account_id, 'Unavailable account', true) : null,
        Array.from(accounts.values(), (a) =>
          option(a.account_id, details(accountName(a), a.ticked ? null : 'Not in this line'), a.account_id === item?.account_id)));
      const amountField = field('', amount);
      function updateCurrency() {
        amountField.firstElementChild.textContent = `Amount (${account.value === item?.account_id ? item.currency : d.currency})`;
      }
      account.addEventListener('change', updateCurrency);
      updateCurrency();
      editor(slot, origin, {title: item ? 'Edit planned inflow' : 'Add planned inflow', setting: PLANNED,
        className: 'rp-plan-form', returnId: item ? origin.id : 'rp-plan-add', focus: label,
        fields: [h('div', {class: 'rp-plan-fields'}, field('Label', label), field('Account', account), field('Date', date),
          amountField), item?.matched_transaction_id ? h('p', {class: 'rp-inflow-note'},
          'Unmatch the deposit before changing the account.') : null],
        validate: () => label.value.trim() ? null : ['Enter a label.', label],
        saveLabel: 'Save inflow', saved: 'Planned inflow saved', save: () => {
          const row = {label: label.value.trim(), date: date.value, amount: amount.valueAsNumber, account_id: account.value};
          return (prev = []) => {
            if (!item) return [...prev, row];
            requireCurrentPlan(prev, item);
            return prev.map((x) => x.id === item.id ? {...x, ...row} : x);
          };
        },
        removeClass: 'rp-plan-delete', removeLabel: 'Delete inflow', removed: 'Planned inflow deleted',
        remove: item ? (prev = []) => {
          requireCurrentPlan(prev, item);
          return prev.filter((x) => x.id !== item.id);
        } : null});
    }

    function requireCurrentPlan(plans, item) {
      const current = plans.find((x) => x.id === item.id);
      // The rendered row also has live deposit details, which aren't part of the saved plan.
      const fields = ['label', 'date', 'amount', 'account_id', 'currency', 'matched_transaction_id'];
      if (!current || fields.some((field) => current[field] !== item[field])) {
        throw new Error('This inflow changed. Reload Forecast before trying again.');
      }
    }

    function changeLink(item, transactionId) {
      return (prev = []) => {
        requireCurrentPlan(prev, item);
        return prev.map((x) => x.id === item.id ? {...x, matched_transaction_id: transactionId} : x);
      };
    }

    async function editMatch(item, slot, origin) {
      const context = h('p', {class: 'rp-inflow-note rp-plan-context'}, details(item.label, receivingAccount(item)));
      if (item.matched_transaction_id) {
        editor(slot, origin, {title: 'Unmatch deposit', setting: PLANNED, className: 'rp-plan-unmatch-form',
          returnId: planActionId(item, 'match'),
          fields: [context, h('p', {class: 'rp-inflow-note'},
            'This puts the expected inflow back in Forecast if it’s still in the selected accounts and dates. The deposit won’t change.')],
          saveLabel: 'Confirm unmatch', saved: 'Deposit unmatched', save: () => changeLink(item, null)});
        return;
      }

      const picker = control('select', 'deposit', {disabled: true, required: true}, option('', 'Choose a deposit', true));
      const status = h('p', {class: 'rp-inflow-note', role: 'status'}, 'Loading posted deposits…');
      const choice = h('div', {hidden: true}, field('Posted deposit', picker));
      const preview = h('div', {class: 'rp-plan-preview'});
      const candidates = new Map();
      const selected = () => candidates.get(picker.value);
      const retry = button('Retry', 'ghost', loadCandidates, {hidden: true});
      const view = editor(slot, origin, {title: 'Match to deposit', setting: PLANNED, className: 'rp-plan-match-form',
        returnId: planActionId(item, 'unmatch'),
        fields: [context, h('p', {class: 'rp-inflow-note'},
          'Forecast will stop projecting this inflow. The posted transaction won’t change.'),
          status, choice, preview, retry],
        ready: () => Boolean(selected()), saveLabel: 'Confirm match', saved: 'Deposit matched',
        save: () => changeLink(item, selected().transaction_id)});
      if (!view) return;

      picker.addEventListener('change', () => {
        preview.replaceChildren(comparison(item, selected()));
        view.syncSave();
      });
      preview.append(comparison(item));
      await loadCandidates();

      async function loadCandidates() {
        if (document.activeElement === retry) view.form.querySelector('h4').focus();
        retry.hidden = true;
        status.textContent = 'Loading posted deposits…';
        try {
          const {candidates: deposits} = await api(`/api/reports/forecast/inflow-matches?id=${encodeURIComponent(item.id)}`);
          if (!view.form.isConnected) return;
          for (const actual of deposits) {
            candidates.set(actual.transaction_id, actual);
            picker.append(option(actual.transaction_id,
              details(formattedAmount(item, actual.amount), fmtDate(actual.date), actual.label)));
          }
          if (candidates.size) {
            picker.disabled = false;
            choice.hidden = false;
            status.textContent = `${candidates.size} posted ${candidates.size === 1 ? 'deposit' : 'deposits'} to choose from.`;
          } else {
            status.textContent = 'No posted deposits are available to match.';
          }
        } catch {
          if (!view.form.isConnected) return;
          status.textContent = 'Couldn’t load posted deposits.';
          retry.hidden = false;
        }
      }
    }
  };
});
