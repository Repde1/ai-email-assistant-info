(() => {
  'use strict';
  const root = document.documentElement;
  const byId = id => document.getElementById(id);
  const all = (selector, scope = document) => Array.from(scope.querySelectorAll(selector));
  const rows = () => all('.mail-row');
  const phone = matchMedia('(max-width: 820px)');
  const drawer = matchMedia('(max-width: 990px)');
  const dark = matchMedia('(prefers-color-scheme: dark)');
  const notice = byId('action-status');
  const refreshMs = Number(byId('live-content').dataset.refresh) * 1000;
  const version = byId('live-content').dataset.ui;
  let selected = '', currentView = '', readerOpen = false;
  let auto = true, busy = false, saving = false, retryNeeded = false;
  let next = Date.now() + refreshMs, interaction = 0, toastTimer, lastScroll = 0;
  let listScroll = 0;
  let theme = 'system';
  try {
    theme = localStorage.getItem('mail-theme') || theme;
    auto = sessionStorage.getItem('mail-paused') !== 'yes';
  } catch { /* Storage is optional. */ }
  function appearance() {
    if (!['light', 'dark', 'system'].includes(theme)) theme = 'system';
    root.dataset.scheme = theme === 'system' ? (dark.matches ? 'dark' : 'light') : theme;
    byId('theme').value = theme;
  }
  function say(text, error = false) {
    clearTimeout(toastTimer);
    notice.replaceChildren(document.createTextNode(text));
    notice.classList.toggle('action-error', error);
    notice.hidden = false;
    if (error) {
      const dismiss = document.createElement('button');
      dismiss.type = 'button';
      dismiss.textContent = 'Dismiss';
      dismiss.addEventListener('click', () => { notice.hidden = true; });
      notice.append(dismiss);
    } else {
      toastTimer = setTimeout(() => { notice.hidden = true; }, 3200);
    }
  }
  const focus = element => element?.focus({preventScroll: true});
  const views = () => all('[data-view]');
  const activeView = () => views().find(v => v.dataset.view === currentView);
  const showRow = row => {
    const list = byId('mail-results');
    if (!row || !list.clientHeight) return;
    const a = row.getBoundingClientRect(), b = list.getBoundingClientRect();
    if (a.top < b.top) list.scrollTop += a.top - b.top;
    else if (a.bottom > b.bottom) list.scrollTop += a.bottom - b.bottom;
  };

  function menu(open, returnFocus = false) {
    open = open && drawer.matches;
    root.classList.toggle('menu-open', open);
    byId('menu').setAttribute('aria-expanded', String(open));
    byId('workspace').inert = open;
    byId('sidebar').inert = drawer.matches && !open;
    if (open) focus(byId('close-menu'));
    else if (returnFocus) focus(byId('menu'));
  }

  function popovers(except) {
    for (const box of all('details.popover[open]')) {
      if (!box.contains(except)) box.open = false;
    }
  }

  // Narrow long lists locally. Search terms live only in this page, and
  // matching ignores button labels and hidden form values.
  const panelSearches = new Map();
  function panelFilters() {
    const lists = {
      'subscription-manager':'subscriptions', 'sender-intelligence':'senders',
      'interest-profile':'topics', 'older-questions':'questions',
      'actions-older':'older actions', 'actions-completed':'completed actions',
      'group-completed':'completed deadlines', 'group-stale':'expired deadlines',
      'bill-inventory':'bills', 'snoozed-reminders':'snoozed messages',
      'priority-history':'corrections'
    };
    for (const [id, label] of Object.entries(lists)) {
      const box = byId(id);
      if (!box) continue;
      const items = all(':scope > .brief-item, :scope > .deadline-row', box);
      if (items.length <= 5 && !panelSearches.has(id)) continue;
      const labels = items.map(item => all('h3, strong, .muted, .task-subject', item)
        .map(part => part.textContent).join(' ').toLowerCase());
      const field = document.createElement('input');
      field.type = 'search';
      field.autocomplete = 'off';
      field.placeholder = 'Find ' + label;
      field.spellcheck = false;
      field.className = 'panel-search';
      field.id = id + '-search';
      field.setAttribute('aria-label', field.placeholder);
      field.value = panelSearches.get(id) || '';
      const count = document.createElement('span');
      count.setAttribute('role', 'status');
      count.className = 'muted';
      const update = () => {
        const term = field.value.trim().toLowerCase();
        if (term) panelSearches.set(id, field.value);
        else panelSearches.delete(id);
        let shown = 0;
        items.forEach((item, index) => {
          item.hidden = Boolean(term && !labels[index].includes(term));
          if (!item.hidden) shown++;
        });
        count.textContent = term ? shown + ' of ' + items.length : '';
      };
      field.addEventListener('input', update);
      box.querySelector('summary').after(field, count);
      update();
    }
  }

  function selectMessage(requested, read, reveal) {
    const list = rows();
    const scroller = byId('mail-results');
    if (scroller.clientHeight) listScroll = scroller.scrollTop;
    const index = Math.max(0, list.findIndex(row => row.dataset.message === requested));
    const nextId = list[index]?.dataset.message || '';
    const changed = nextId !== selected;
    selected = nextId;
    readerOpen = Boolean(selected && read);
    root.classList.toggle('reading', readerOpen && currentView === 'inbox');
    if (scroller.clientHeight) scroller.scrollTop = listScroll;
    for (const row of list) {
      if (row.dataset.message === selected && (!phone.matches || readerOpen)) row.setAttribute('aria-current', 'true');
      else row.removeAttribute('aria-current');
    }
    for (const card of all('.mail')) card.hidden = card.id !== selected;
    for (const group of all('.conversation')) group.hidden = !group.querySelector('.mail:not([hidden])');
    if (!selected) return;
    byId('position').textContent = (index + 1) + ' of ' + list.length;
    for (const button of all('[data-step]')) button.disabled = index + Number(button.dataset.step) < 0 || index + Number(button.dataset.step) >= list.length;
    if (changed) document.querySelector('.reader-content').scrollTop = 0;
    if (reveal) showRow(list[index]);
  }

  function route({initial = false, refreshing = false, focusView = false} = {}) {
    const token = location.hash.slice(1);
    const target = token ? byId(token) : null;
    const card = target?.matches('.mail') ? target : null;
    const screen = views().find(v => v.dataset.view === token) || target?.closest('[data-view]') || byId('inbox');
    const changed = currentView !== screen.dataset.view;
    currentView = screen.dataset.view;
    const inbox = currentView === 'inbox';
    for (const v of views()) v.hidden = v !== screen;
    for (const link of all('[data-nav]')) {
      if (link.dataset.nav === screen.dataset.group) link.setAttribute('aria-current', 'page');
      else link.removeAttribute('aria-current');
    }
    root.classList.toggle('tool-open', !inbox);
    byId('toolbar').hidden = !inbox;
    const heading = byId('view-title');
    heading.hidden = inbox;
    heading.textContent = screen.getAttribute('aria-label');
    document.title = heading.textContent + ' · AI Mail Assistant';
    if (changed && !refreshing) screen.scrollTop = 0;
    const unavailable = /^mail-[a-f0-9]{24}$/.test(token) && !card;
    if (unavailable) {
      history.replaceState(null, '', location.pathname + location.search + '#inbox');
      if (!refreshing) say('This message is outside the current view. Try All history.');
    }
    if (inbox) {
      selectMessage(card?.id || selected, Boolean(card), !refreshing && (initial || Boolean(card) || phone.matches));
      if (focusView) {
        if (card && phone.matches) focus(card);
        else if (token === 'inbox' || token === 'mail-results') focus(rows().find(r => r.dataset.message === selected) || byId('mail-results'));
      }
    } else if (!refreshing) {
      root.classList.remove('reading');
      if (focusView) focus(heading);
      if (target && screen.dataset.view !== target.id && screen.contains(target)) {
        if (target.matches('details')) target.open = true;
        if (initial || focusView) target.scrollIntoView({block:'nearest'});
      }
    }
  }

  function navigate(hash, focusView = true, replace = false) {
    if (location.hash !== hash) history[replace ? 'replaceState' : 'pushState'](null, '', hash);
    route({focusView});
  }

  function step(delta) {
    const list = rows();
    const i = list.findIndex(row => row.dataset.message === selected);
    const nextRow = list[i + delta];
    if (!nextRow) return;
    navigate(nextRow.hash, true, readerOpen);
    if (!phone.matches && document.activeElement?.matches('.mail-row')) focus(nextRow);
  }
  function editTarget(target) {
    return target?.matches('input,textarea,select,[contenteditable="true"]');
  }

  document.addEventListener('click', e => {
    const el = e.target.closest('button, a, summary');
    popovers(el || e.target);
    if (!el || e.defaultPrevented || e.button || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    if (el.matches('summary')) {
      const box = el.parentElement;
      if (box.classList.contains('popover')) popovers(box);
      else if (!box.open) requestAnimationFrame(() => {
        // Reveal the controls, without scrolling past the section title.
        if (!box.open) return;
        const pane = box.closest('.reader-content, .tool-view');
        if (!pane) return;
        const rect = box.getBoundingClientRect(), area = pane.getBoundingClientRect();
        if (rect.bottom > area.bottom) pane.scrollTop += Math.min(rect.top - area.top, rect.bottom - area.bottom + 12);
      });
      return;
    }
    if (el.id === 'menu') { menu(true); return; }
    if (el.id === 'close-menu' || el.id === 'shade') { menu(false, true); return; }
    if (el.classList.contains('close-popup')) {
      const box = el.closest('.popover');
      box.open = false;
      focus(box.querySelector('summary'));
      return;
    }
    if (el.id === 'auto-toggle') { setAuto(!auto); return; }
    if (el.id === 'refresh-view') {
      e.preventDefault();
      refresh('manual');
      return;
    }
    if (el.dataset.step) { step(Number(el.dataset.step)); return; }
    if (!el.matches('a')) return;
    if (el.classList.contains('open-message') && byId(el.hash.slice(1))) {
      e.preventDefault();
      navigate(el.hash);
      return;
    }
    if (el.getAttribute('href')?.startsWith('#')) {
      e.preventDefault();
      menu(false);
      popovers(null);
      const fromRow = el.classList.contains('mail-row');
      navigate(el.hash, true, fromRow && readerOpen && !phone.matches);
    }
  });

  document.addEventListener('keydown', event => {
    if (event.isComposing || event.defaultPrevented) return;
    if (root.classList.contains('menu-open')) {
      if (event.key === 'Escape') { menu(false, true); event.preventDefault(); }
      if (event.key === 'Tab') {
        const items = all('#sidebar button, #sidebar a');
        if (event.shiftKey && document.activeElement === items[0]) { focus(items.at(-1)); event.preventDefault(); }
        else if (!event.shiftKey && document.activeElement === items.at(-1)) { focus(items[0]); event.preventDefault(); }
      }
      return;
    }
    if (event.key === 'Escape') {
      const opened = document.querySelector('.popover[open]');
      if (opened) {
        event.preventDefault();
        opened.open = false;
        focus(opened.querySelector('summary'));
      } else if (editTarget(event.target)) {
        event.target.blur();
      } else if (currentView !== 'inbox' || readerOpen) {
        event.preventDefault();
        navigate('#inbox');
      }
      return;
    }
    if (event.altKey || event.metaKey || event.ctrlKey || editTarget(event.target)) return;
    if (event.key === '/') {
      event.preventDefault();
      if (currentView !== 'inbox' || (readerOpen && phone.matches)) navigate('#inbox', false);
      byId('q').focus();
      byId('q').select();
      return;
    }
    if (currentView !== 'inbox' || document.querySelector('.popover[open]')) return;
    if (event.key === 'j' || event.key === 'k') {
      event.preventDefault();
      step(event.key === 'j' ? 1 : -1);
    }
  });

  document.addEventListener('change', event => {
    if (event.target.id === 'auto-setting') setAuto(event.target.checked);
    if (event.target.id === 'theme') {
      theme = event.target.value;
      try { localStorage.setItem('mail-theme', theme); } catch { /* Optional. */ }
      appearance();
    }
  });
  window.addEventListener('hashchange', () => {
    menu(false);
    popovers(null);
    route({focusView:true});
  });
  drawer.addEventListener('change', () => menu(false));
  phone.addEventListener('change', () => route());
  dark.addEventListener('change', appearance);

  function formatDuration(ms) {
    let mins = Math.ceil(Math.abs(ms) / 60000);
    if (mins < 1) return 'now';
    const d = Math.floor(mins / 1440), h = Math.floor((mins % 1440) / 60), m = mins % 60;
    return [d ? d + 'd' : '', h ? h + 'h' : '', m ? m + 'm' : ''].filter(Boolean).join(' ') || '<1m';
  }
  function updateCountdowns() {
    const now = Date.now();
    document.querySelectorAll('[data-due-ms]').forEach(el => {
      const left = Number(el.dataset.dueMs) - now;
      if (!Number.isFinite(left)) return;
      let state, label;
      if (el.dataset.completed === '1') { state='completed'; label='Completed'; }
      else if (left < -86400000) { state='stale'; label='Stale · ' + formatDuration(left) + ' overdue'; }
      else if (left < 0) { state='overdue'; label='Overdue by ' + formatDuration(left); }
      else if (left <= 172800000) { state='soon'; label='Due in ' + formatDuration(left); }
      else { state='upcoming'; label='Due in ' + formatDuration(left); }
      el.textContent = label;
      for (const x of ['completed','stale','overdue','soon','upcoming']) el.classList.toggle('state-' + x, x === state);
    });
  }

  // Keep edits in memory only. A refresh must never persist message data in
  // browser storage or copy a draft to a different message.
  const fields = () => all('form input:not([type=hidden]), form select');
  function dirty(el) {
    if (el.matches('select')) {
      const original = all('option', el).find(option => option.defaultSelected) || el.options[0];
      return el.value !== original?.value;
    }
    if (el.type === 'checkbox') return el.checked !== el.defaultChecked;
    return el.value !== el.defaultValue;
  }
  function fieldKey(el) {
    const box = el.closest('details[id], form[id]');
    return el.id || [box?.id, el.name, el.type].join(':');
  }
  function snapshot(submitted) {
    const drafts = new Map();
    for (const el of fields()) {
      if (el.form !== submitted && dirty(el)) drafts.set(fieldKey(el), el.type === 'checkbox' ? el.checked : el.value);
    }
    const open = new Map(all('details[id]').map(el => [el.id, el.open]));
    const active = document.activeElement;
    const index = rows().findIndex(r => r.dataset.message === selected);
    const list = byId('mail-results');
    const anchor = rows().find(r => r.getBoundingClientRect().bottom > list.getBoundingClientRect().top);
    const focused = active?.id || active?.closest('summary')?.parentElement?.id;
    return {
      drafts, open, index, focused, summary: active?.matches('summary'), focusRow: active?.dataset.message,
      field: editTarget(active) ? fieldKey(active) : null, cursor: active?.selectionStart,
      listTop: list.clientHeight ? list.scrollTop : listScroll,
      anchor: anchor?.dataset.message, offset: anchor?.getBoundingClientRect().top,
      readerTop: document.querySelector('.reader-content')?.scrollTop || 0,
      panelTop: activeView()?.scrollTop || 0, sidebarTop: byId('sidebar').scrollTop
    };
  }
  function replaceContent(content, submitted) {
    const old = snapshot(submitted);
    const previous = selected;
    byId('live-content').replaceWith(content);
    panelFilters();
    for (const el of all('details[id]')) if (old.open.has(el.id)) el.open = old.open.get(el.id);
    for (const el of fields()) {
      const key = fieldKey(el);
      if (!old.drafts.has(key)) continue;
      const value = old.drafts.get(key);
      if (el.type === 'checkbox') el.checked = value;
      else if (!el.matches('select') || all('option', el).some(opt => opt.value === value)) el.value = value;
    }
    if (selected && !byId(selected)) {
      selected = rows()[Math.max(0, Math.min(old.index, rows().length - 1))]?.dataset.message || '';
      if ('#' + previous === location.hash) {
        const key = phone.matches || !selected ? 'inbox' : selected;
        history.replaceState(null, '', '#' + key);
      }
    }
    appearance();
    menu(root.classList.contains('menu-open'));
    listScroll = old.listTop;
    route({refreshing:true});
    activeView().scrollTop = old.panelTop;
    byId('sidebar').scrollTop = old.sidebarTop;
    const list = byId('mail-results');
    list.scrollTop = old.listTop;
    const anchor = rows().find(row => row.dataset.message === old.anchor);
    if (anchor && old.listTop && list.clientHeight) list.scrollTop += anchor.getBoundingClientRect().top - old.offset;
    if (previous === selected && selected) document.querySelector('.reader-content').scrollTop = old.readerTop;
    if (previous !== selected && selected) showRow(rows().find(row => row.dataset.message === selected));
    let el = old.focused ? byId(old.focused) : null;
    if (old.summary) el = el?.querySelector('summary');
    if (old.focusRow) el = rows().find(row => row.dataset.message === old.focusRow);
    if (old.field) el = fields().find(field => fieldKey(field) === old.field);
    focus(el);
    if (el && old.cursor != null && el.setSelectionRange) el.setSelectionRange(old.cursor, old.cursor);
    updateCountdowns();
  }

  function setAuto(enabled) {
    auto = enabled;
    try { sessionStorage.setItem('mail-paused', auto ? 'no' : 'yes'); } catch { /* Private mode */ }
    next = Date.now() + refreshMs;
    showStatus();
    say(auto ? 'Auto-refresh on' : 'Auto-refresh paused for this tab');
  }
  function showStatus() {
    const button = byId('auto-toggle');
    const text = !auto ? 'Paused' : retryNeeded ? 'Offline' : 'Live';
    byId('auto-setting').checked = auto;
    button.classList.toggle('offline', retryNeeded);
    button.querySelector('span').textContent = text;
    button.setAttribute('aria-pressed', String(auto));
    button.title = auto ? 'Pause auto-refresh' : 'Resume auto-refresh';
    byId('live-status').textContent = retryNeeded ? 'Update failed. Showing saved results.' : auto ? 'Auto-refresh on' : 'Auto-refresh paused';
    root.toggleAttribute('data-busy', busy);
    root.toggleAttribute('data-saving', saving);
  }
  function holdRefresh() {
    return !auto || document.hidden || root.classList.contains('menu-open') ||
      Date.now() - interaction < 1800 || Date.now() - lastScroll < 800 ||
      editTarget(document.activeElement) || document.querySelector('.popover[open]') ||
      !window.getSelection().isCollapsed || fields().some(dirty);
  }
  let backgroundRequest;
  async function request(url, options = {}, background = false) {
    const controller = new AbortController();
    if (background) backgroundRequest = controller;
    const timer = setTimeout(() => controller.abort('timeout'), 15000);
    try {
      const response = await fetch(url, {mode:'same-origin', credentials:'same-origin', redirect:'error', cache:'no-store',
        ...options, signal:controller.signal});
      const text = await response.text();
      return {status:response.status, text};
    } finally {
      clearTimeout(timer);
      if (backgroundRequest === controller) backgroundRequest = null;
    }
  }
  async function reload(background, submitted) {
    const response = await request(location.pathname + location.search, {}, background);
    if (background && holdRefresh()) return false;
    if (response.status !== 200) throw new Error('Read failed');
    const page = new DOMParser().parseFromString(response.text, 'text/html');
    const content = page.getElementById('live-content');
    if (!content || content.dataset.cacheOk !== '1' || !content.querySelector('#inbox')) throw new Error('Cache unavailable');
    if (content.dataset.ui !== version) {
      say('A dashboard update is available. Reload this tab to use it.', true);
      return false;
    }
    replaceContent(content, submitted);
    retryNeeded = false;
    return true;
  }
  async function refresh(kind) {
    if (busy || saving) return;
    const background = kind === 'auto';
    busy = true;
    showStatus();
    try {
      const updated = await reload(background, null);
      if (updated && !background) say('Saved mail refreshed');
    } catch (error) {
      if (error !== 'saving') {
        if (!retryNeeded || !background) say('Refresh failed. Keeping the current view. Check System or try again.', true);
        retryNeeded = true;
      }
    } finally {
      busy = false;
      next = Date.now() + refreshMs;
      showStatus();
    }
  }
  function confirmation(data) {
    const choice = data.get('choice');
    const actions = {
      complete_deadline:'Deadline marked complete', complete_action:'Action marked complete',
      snooze_set:'Snoozed. Find it in Reminders.', snooze_cancel:'Reminder removed',
      quiet_save:'Quiet hours saved', mobile_save:'Mobile notification settings saved',
      set_priority:'Priority updated', reset_priority:'Automatic priority restored',
      sender_vip:'Sender marked VIP', sender_auto:'Automatic sender settings restored', sender_muted:'Sender muted',
      skip:'Question skipped', like:'Interest saved', dislike:'Interest saved'
    };
    if (data.has('summary_language')) return 'Summary language saved. Translations run in the background.';
    return actions[choice] || 'Preference saved';
  }
  async function save(form, button) {
    if (saving) return;
    if (busy && !backgroundRequest) { say('Refresh in progress. Please save again in a moment.'); return; }
    backgroundRequest?.abort('saving');
    saving = true;
    showStatus();
    const data = new URLSearchParams(new FormData(form));
    if (button?.name) data.set(button.name, button.value);
    let saved = false;
    try {
      const response = await request('/feedback', {method:'POST', body:data, headers:{Accept:'application/json'}});
      if (response.status !== 204) {
        const errors = {
          400: data.get('choice') === 'snooze_set' ? 'Choose a future time outside the 48-hour deadline window. Urgent or completed mail cannot be snoozed.' : 'This change is unavailable. Refresh and check your selection.',
          401: 'Sign in again before saving.',
          403: 'This page has expired or access changed. Refresh and try again.',
          409: 'Mobile delivery is busy. Try saving again in a moment.',
          503: 'Local storage is busy or unavailable. Try again shortly.'
        };
        say(errors[response.status] || 'Unable to save. Refresh and try again.', true);
        return;
      }
      saved = true;
      if (await reload(false, form)) say(confirmation(data));
    } catch {
      retryNeeded = true;
      say(saved ? 'Saved, but the view could not refresh. Press Refresh to reload.' :
        'Could not confirm the change. Refresh to check before trying again.', true);
    } finally {
      saving = false;
      next = Date.now() + refreshMs;
      showStatus();
    }
  }
  document.addEventListener('submit', event => {
    if (!event.target.matches('form.feedback')) return;
    event.preventDefault();
    save(event.target, event.submitter);
  });
  for (const type of ['pointerdown', 'keydown', 'input']) {
    document.addEventListener(type, () => { interaction = Date.now(); }, {capture:true, passive:true});
  }
  document.addEventListener('scroll', event => {
    lastScroll = Date.now();
    if (event.target.id === 'mail-results' && event.target.clientHeight) listScroll = event.target.scrollTop;
  }, {capture:true, passive:true});
  function tick() {
    if (document.hidden) return;
    updateCountdowns();
    if (Date.now() >= next && !busy && !saving && !holdRefresh()) refresh('auto');
  }
  root.classList.add('app');
  panelFilters();
  appearance();
  menu(false);
  route({initial:true});
  showStatus();
  updateCountdowns();
  document.addEventListener('visibilitychange', tick);
  setInterval(tick, 1000);
})();
