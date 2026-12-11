/* Side drawers: everything about one key, or one user, in one place.
 *
 * A drawer opens over whatever page is showing, so a key or user named on any
 * page (Live, Requests, failover events, Audit) opens its details without
 * leaving it. On the Keys and Users pages the address follows the drawer
 * (#/keys/<id>, #/users/<id>), so a link to it can be shared.
 *
 * The drawer keeps itself fresh like the pages do: it reloads when the change
 * feed reports a change to what it shows, and every few seconds while open,
 * except while its settings form has unsaved edits or a dialog is open.
 *
 * Loaded before app.js; everything it calls from there is called at run time.
 */

const DRAWER_REFRESH_MS = 15000;

const KEY_DRAWER_TABS = [
  ['status', 'Status'],
  ['settings', 'Settings'],
  ['errors', 'Errors'],
  ['performance', 'Performance'],
];

const USER_DRAWER_TABS = [
  ['overview', 'Overview'],
  ['keys', 'API keys'],
  ['sessions', 'Sessions'],
  ['requests', 'Requests'],
];

const drawerState = {
  kind: null,
  id: null,
  tab: null,
  data: null,
  loadedAt: 0,
  busy: false,
  dirty: false,
  ticket: 0,
  /* The settings form while it has unsaved edits, so a tab switch keeps them. */
  editing: null,
  perfDays: '7',
  onlyFailed: true,
  status: null,
  parts: null,
};

function drawerNode() {
  return document.getElementById('drawer');
}

function drawerOpen() {
  const node = drawerNode();
  return Boolean(node && !node.hidden && drawerState.kind);
}

/* -- the frame ---------------------------------------------------------------- */

function mountDrawer(kind, id, tabs, tab) {
  const node = drawerNode();
  drawerState.kind = kind;
  drawerState.id = id;
  drawerState.tab = tab;
  drawerState.data = null;
  drawerState.dirty = false;
  drawerState.editing = null;
  drawerState.ticket += 1;
  drawerState.status = createStatus();

  const title = el('h3', 'drawer-title', 'Loading…');
  title.id = 'drawer-title';
  const subtitle = el('div', 'drawer-subtitle');
  const close = button('', 'icon-button', () => closeDrawer());
  close.append(uiIcon('close', 18));
  close.setAttribute('aria-label', 'Close details');
  const heading = el('div', 'drawer-heading');
  heading.append(title, subtitle);
  const head = el('header', 'drawer-head');
  head.append(heading, close);

  const actions = el('div', 'drawer-actions');
  const bar = el('div', 'lf-tabs drawer-tabs');
  bar.setAttribute('role', 'tablist');
  const tabButtons = {};
  for (const [tabId, label] of tabs) {
    const tabButton = el('button', 'lf-tab', label);
    tabButton.type = 'button';
    tabButton.setAttribute('role', 'tab');
    tabButton.addEventListener('click', () => selectDrawerTab(tabId));
    tabButtons[tabId] = tabButton;
    bar.append(tabButton);
  }
  const body = el('div', 'drawer-body');
  body.setAttribute('role', 'tabpanel');
  const updated = el('span', 'page-updated');

  const statusRow = el('div', 'drawer-status');
  statusRow.append(drawerState.status.node, updated);
  node.replaceChildren(head, actions, statusRow, bar, body);
  drawerState.parts = { title, subtitle, actions, body, tabButtons, updated };
  node.hidden = false;
  document.body.classList.add('drawer-is-open');
  paintDrawerTabs();
  close.focus();
}

function paintDrawerTabs() {
  const parts = drawerState.parts;
  for (const [tabId, tabButton] of Object.entries(parts.tabButtons)) {
    const active = tabId === drawerState.tab;
    tabButton.classList.toggle('is-active', active);
    tabButton.setAttribute('aria-selected', String(active));
  }
}

function selectDrawerTab(tab) {
  if (!drawerOpen() || !drawerState.parts.tabButtons[tab]) {
    return;
  }
  drawerState.tab = tab;
  paintDrawerTabs();
  drawDrawerTab();
}

/* The address follows the drawer on its own page only; elsewhere it stays put. */
function drawerHash(kind, id) {
  const page = kind === 'key' ? 'keys' : 'users';
  if (currentPage.id !== page) {
    return;
  }
  const want = id ? '#/' + page + '/' + encodeURIComponent(id) : '#/' + page;
  if (window.location.hash !== want) {
    history.replaceState(null, '', want);
  }
}

async function closeDrawer({ keepHash = false, force = false } = {}) {
  if (!drawerOpen()) {
    drawerState.kind = null;
    return true;
  }
  if (drawerState.dirty && !force && !keepHash) {
    const discard = await confirmAction({
      title: 'Discard unsaved changes?',
      message: 'The settings of this key were edited but not saved.',
      confirmLabel: 'Discard changes',
    });
    if (!discard) {
      return false;
    }
  }
  const kind = drawerState.kind;
  const node = drawerNode();
  node.hidden = true;
  node.replaceChildren();
  document.body.classList.remove('drawer-is-open');
  drawerState.kind = null;
  drawerState.id = null;
  drawerState.data = null;
  drawerState.dirty = false;
  drawerState.editing = null;
  drawerState.ticket += 1;
  if (!keepHash) {
    drawerHash(kind, null);
  }
  repaintSelection(kind);
  return true;
}

function closeDrawerFor(kind, id) {
  if (drawerState.kind === kind && drawerState.id === id) {
    closeDrawer({ force: true });
  }
}

/* The table under the drawer marks the row it shows. */
function repaintSelection(kind) {
  if (kind === 'key' && currentPage.id === 'keys') {
    drawPoolKeysTable();
  } else if (kind === 'user' && currentPage.id === 'users') {
    drawUsers();
  }
}

/* Escape closes the drawer when no dialog is over it. */
document.addEventListener('keydown', (event) => {
  if (event.key === 'Escape' && drawerOpen() && !els.modal.open && !event.defaultPrevented) {
    closeDrawer();
  }
});

/* Reports an action's outcome in the drawer when it shows that entity. */
function drawerReport(kind, id, message, tone) {
  if (drawerOpen() && drawerState.kind === kind && (!id || drawerState.id === id)) {
    drawerState.status.report(message, tone);
    return true;
  }
  return false;
}

/* The status line an action on a key reports through. */
function keyActionStatus(keyId) {
  if (drawerOpen() && drawerState.kind === 'key' && drawerState.id === keyId) {
    return drawerState.status;
  }
  if (poolKeys.panel && currentPage.id === 'keys') {
    return poolKeys.panel;
  }
  return createStatus();
}

/* -- freshness ---------------------------------------------------------------- */

function drawerCanRefresh() {
  return drawerOpen() && !drawerState.dirty && !els.modal.open && !document.hidden && !drawerState.busy;
}

/* Reload the drawer's data and redraw the open tab, keeping its scroll. */
async function refreshDrawer() {
  if (!drawerCanRefresh()) {
    return;
  }
  await loadDrawer(true);
}

/* Called by the shell every second (`force` when the tab comes back). */
function drawerTick(force) {
  if (!drawerOpen()) {
    return;
  }
  const parts = drawerState.parts;
  if (drawerState.loadedAt) {
    const age = Math.round((Date.now() - drawerState.loadedAt) / 1000);
    parts.updated.textContent =
      (age < 2 ? 'Updated just now' : 'Updated ' + humanizeSeconds(age) + ' ago') +
      (drawerState.dirty ? ' · auto-refresh paused while you edit' : '');
  }
  if ((force || Date.now() - drawerState.loadedAt >= DRAWER_REFRESH_MS) && drawerCanRefresh()) {
    refreshDrawer();
  }
}

/* The change feed reported changes: reload if one is about what the drawer shows. */
function drawerChanged(changes) {
  if (!drawerOpen()) {
    return;
  }
  const relevant = changes.some((change) => {
    const action = String(change.action || '');
    if (drawerState.kind === 'key') {
      if (action.startsWith('pool_key')) {
        return !change.target || change.target === drawerState.id;
      }
      return action.startsWith('pool_model') || action.startsWith('pool_group') || action.startsWith('config');
    }
    return action.startsWith('account') && (!change.target || change.target === drawerState.id);
  });
  if (relevant) {
    refreshDrawer();
  }
}

async function loadDrawer(quiet) {
  const ticket = drawerState.ticket;
  const kind = drawerState.kind;
  drawerState.busy = true;
  if (!quiet) {
    drawerState.parts.body.replaceChildren(el('p', 'note', 'Loading…'));
  }
  try {
    const data = kind === 'key' ? await loadKeyDrawerData(drawerState.id) : await loadUserDrawerData(drawerState.id);
    if (ticket !== drawerState.ticket) {
      return;
    }
    drawerState.data = data;
    drawerState.loadedAt = Date.now();
    paintDrawerHead();
    await drawDrawerTab(quiet);
    drawerTick(false);
  } catch (err) {
    if (ticket !== drawerState.ticket || ignorable(err)) {
      return;
    }
    const gone = err.status === 404;
    drawerState.status.report(
      gone ? (kind === 'key' ? 'This key no longer exists.' : 'This user no longer exists.') : err.message,
      'error'
    );
    if (!quiet || gone) {
      drawerState.parts.body.replaceChildren(el('p', 'note', gone ? 'It was removed.' : 'Could not load the details.'));
      drawerState.parts.actions.replaceChildren();
    }
  } finally {
    if (ticket === drawerState.ticket) {
      drawerState.busy = false;
    }
  }
}

async function drawDrawerTab(quiet) {
  if (!drawerState.data) {
    return;
  }
  const body = drawerState.parts.body;
  const scroll = body.scrollTop;
  const ticket = drawerState.ticket;
  const tab = drawerState.tab;
  const draw = drawerState.kind === 'key' ? KEY_TAB_DRAWERS[tab] : USER_TAB_DRAWERS[tab];
  const box = el('div', 'stack drawer-tab');
  if (!quiet) {
    body.replaceChildren(el('p', 'note', 'Loading…'));
  }
  try {
    const nodes = await draw(drawerState.data, box);
    if (ticket !== drawerState.ticket || tab !== drawerState.tab) {
      return;
    }
    if (nodes) {
      box.append(...[].concat(nodes));
    }
    body.replaceChildren(box);
    body.scrollTop = scroll;
  } catch (err) {
    if (ticket !== drawerState.ticket || ignorable(err)) {
      return;
    }
    body.replaceChildren(el('p', 'note', 'Could not load this tab: ' + err.message));
  }
}

/* A titled block inside a drawer tab. */
function drawerSection(title, ...nodes) {
  const section = el('section', 'drawer-section');
  section.append(el('h4', null, title), ...nodes.filter(Boolean));
  return section;
}

/* Field / value rows, two columns. */
function factList(rows) {
  const list = el('dl', 'fact-list');
  for (const [name, value] of rows) {
    if (value === null || value === undefined || value === '') {
      continue;
    }
    const term = el('dt', null, name);
    const detail = el('dd');
    if (value instanceof Node) {
      detail.append(value);
    } else {
      detail.textContent = String(value);
    }
    list.append(term, detail);
  }
  return list;
}

/* A line of text with a copy button, for ids and model strings. */
function copyLine(text, title) {
  const line = el('span', 'model-string');
  line.append(el('code', null, text), copyButton(text, title || 'Copy ' + text));
  return line;
}

/* -- key drawer ------------------------------------------------------------------- */

function openKeyDrawer(id, tab) {
  if (!id) {
    return;
  }
  if (els.modal.open) {
    closeModal();
  }
  if (drawerOpen() && drawerState.kind === 'key' && drawerState.id === id) {
    if (tab) {
      selectDrawerTab(tab);
    }
    return;
  }
  const open = () => {
    mountDrawer('key', id, KEY_DRAWER_TABS, tab || 'status');
    drawerHash('key', id);
    repaintSelection('key');
    loadDrawer(false);
  };
  if (drawerOpen() && drawerState.dirty) {
    closeDrawer().then((closed) => closed && open());
    return;
  }
  open();
}

/* Countdowns need moments, not "seconds left as of the load". */
function stampUtilKey(key, loadedAt) {
  if (key.cooldown_remaining_s) {
    key._cooldownUntil = loadedAt + key.cooldown_remaining_s * 1000;
  }
  if (key.seconds_to_reset !== null && key.seconds_to_reset !== undefined) {
    key._resetAt = loadedAt + key.seconds_to_reset * 1000;
  }
  for (const cooling of key.cooling_models || []) {
    cooling._until = loadedAt + (cooling.seconds_remaining || 0) * 1000;
  }
  return key;
}

async function loadKeyDrawerData(id) {
  const [record, utilization, groupList, config] = await Promise.allSettled([
    apiFetch(keyActionPath(id, '')),
    apiFetch(UTILIZATION_PATH),
    loadGroups(),
    apiFetch(CONFIG_PATH),
  ]);
  if (record.status === 'rejected') {
    throw record.reason;
  }
  const loadedAt = Date.now();
  const util =
    utilization.status === 'fulfilled'
      ? (utilization.value.keys || []).find((key) => key.key_id === id) || null
      : null;
  /* The list on the Keys page shows the same key: keep its row in step. */
  if (poolKeys.records.some((entry) => entry.id === id)) {
    replaceRecord(record.value);
  }
  return {
    record: record.value,
    util: util ? stampUtilKey(util, loadedAt) : null,
    groupsKnown: groupList.status === 'fulfilled' && groups.supported,
    config: config.status === 'fulfilled' ? config.value : null,
  };
}

function paintDrawerHead() {
  if (drawerState.kind === 'key') {
    paintKeyHead(drawerState.data);
  } else {
    paintUserHead(drawerState.data);
  }
}

function paintKeyHead(data) {
  const { record } = data;
  const parts = drawerState.parts;
  parts.title.textContent = keyName(record);
  const line = el('div', 'cell-line');
  line.append(
    el('span', 'badge badge--' + record.state, STATE_LABELS[record.state] || record.state),
    el('span', 'note', providerName(record.provider) + (record.key_hint ? ' · ' + record.key_hint : '')),
    el('span', 'cell-id', shortId(record.id))
  );
  line.lastChild.title = record.id;
  parts.subtitle.replaceChildren(line);

  const status = drawerState.status;
  const suspended = record.state === 'suspended';
  const toggle = button(suspended ? 'Resume' : 'Suspend', 'ghost btn-sm', () => setKeySuspended(record, !suspended, status));
  toggle.title = suspended ? 'Return this key to rotation' : 'Take this key out of rotation';
  const test = button('Test', 'ghost btn-sm', () => showTestKey(record));
  test.title = 'Send one tiny request through this key to check it answers';
  const limits = button('Provider limits', 'ghost btn-sm', () => showProviderLimits(record));
  limits.title = 'Ask the provider what it reports for this key (read-only)';
  const copy = button('Copy key', 'ghost btn-sm', () => copyProviderKey(record, status));
  copy.title = 'Copy this provider key to the clipboard (needs PALIMPSEST_ALLOW_KEY_REVEAL=true; audited)';
  const remove = button('Remove', 'ghost btn-sm danger', () => removeKey(record, status));
  const actions = [toggle, test, limits, copy, remove];
  if (currentPage.id !== 'keys') {
    const page = el('a', 'ghost btn-sm drawer-page-link', 'Open in Keys');
    page.href = '#/keys/' + encodeURIComponent(record.id);
    actions.unshift(page);
  }
  parts.actions.replaceChildren(...actions);
}

/* "7 of 100 requests used · 93 left" with its bar, outside a table. */
function budgetLine(used, cap, unit) {
  const cell = budgetCell(used, cap, unit);
  const box = el('div', 'usage-cell');
  box.append(...cell.childNodes);
  return box;
}

function keyStatusTab(data) {
  const { record, util } = data;
  const sections = [];

  const state = el('div', 'stack-tight');
  state.append(keyStatusLine(record.state, util));
  if (record.state === 'suspended' && util && util.pause_reason === 'auth') {
    state.append(
      el(
        'p',
        'note',
        data.config && data.config.auto_resume_suspended
          ? 'The provider refused this key. It is re-tested in the background and resumed when it is accepted again.'
          : 'The provider refused this key. Resume it once the key is fixed.'
      )
    );
  }
  const streak = Object.entries(record.failure_streak || {}).filter(([, count]) => count > 0);
  if (streak.length) {
    const badges = el('div', 'cell-line');
    for (const [model, count] of streak.sort((a, b) => b[1] - a[1])) {
      const badge = el('span', 'badge badge--cooldown', model + ' · ' + count + ' failure' + (count === 1 ? '' : 's') + ' in a row');
      badge.title = 'Consecutive failures: each one pauses this model on this key for longer, until it answers again.';
      badges.append(badge);
    }
    state.append(el('span', 'note', 'Failing in a row:'), badges);
  }
  sections.push(drawerSection('State', state));

  const cooling = util ? util.cooling_models || [] : [];
  if (cooling.length) {
    const status = drawerState.status;
    const rows = dataTable(
      [
        { label: 'Model', cell: (row) => row.model },
        { label: 'Why', cell: (row) => PAUSE_REASONS[row.reason] || row.reason || 'paused' },
        { label: 'Back', cell: (row) => backInNode(row._until || Date.now() + (row.seconds_remaining || 0) * 1000, null) },
        {
          label: '',
          cell: (row) => {
            const clear = button('Clear', 'ghost btn-sm', () =>
              status.run(
                () => clearModelPause(row.model, null, record.id),
                async () => {
                  status.report(row.model + ': pause lifted on this key. The next request decides again.', 'ok');
                  await reloadKeys();
                  await refreshDrawer();
                }
              )
            );
            clear.title = 'Lift this model’s pause on this key only';
            return clear;
          },
        },
      ],
      cooling,
      ''
    );
    sections.push(drawerSection('Paused models', el('p', 'note', 'The key keeps serving its other models.'), rows));
  }

  const usageBox = el('div', 'stack-tight');
  if (util) {
    usageBox.append(
      el('span', 'note', 'Requests'),
      budgetLine(util.used, util.daily_cap, 'requests'),
      el('span', 'note', 'Tokens'),
      budgetLine(util.tokens_used, util.token_cap, 'tokens')
    );
    const renew = el('div', 'cell-line');
    renew.append(el('span', 'note', 'Renews in'));
    if (util._resetAt) {
      renew.append(countdownNode('strong', null, util._resetAt, (seconds) => (seconds > 0 ? countdownText(seconds) : 'now')));
    }
    if (util.next_reset_at || record.next_reset_at) {
      renew.append(el('span', 'note', 'at ' + formatDate(util.next_reset_at || record.next_reset_at)));
    }
    renew.append(el('span', 'note', '· window ' + (record.reset_period_hours || 24) + ' h'));
    usageBox.append(renew);
  } else {
    usageBox.append(el('p', 'note', 'Utilization is not available right now.'));
  }
  sections.push(drawerSection('Usage this period', usageBox));

  const limitParts = util ? providerLimitParts(util.provider_limits) : null;
  const limitsBox = el('div', 'stack-tight');
  limitsBox.append(
    el('p', 'note', limitParts ? limitParts.join(' · ') : 'The provider has not sent rate-limit headers for this key yet.')
  );
  const ask = button('Ask the provider (read-only)', 'ghost btn-sm', () => showProviderLimits(record));
  limitsBox.append(ask);
  sections.push(drawerSection('Provider limits', limitsBox));

  const routing = [];
  if (record.priority !== undefined) {
    routing.push(['Priority', String(record.priority) + ' (lower is tried first)']);
  }
  if (record.weight !== undefined) {
    routing.push(['Weight', String(record.weight)]);
  }
  routing.push(['Supermode', record.supermode === false ? 'Off: supermode skips this key' : 'On']);
  if (data.config && data.config.routing_strategy) {
    routing.push(['Gateway strategy', STRATEGY_LABELS[data.config.routing_strategy] || data.config.routing_strategy]);
  }
  const routingBox = el('div', 'stack-tight');
  routingBox.append(factList(routing));

  if (data.groupsKnown) {
    const member = groupsOfKey(record.id);
    if (member.length) {
      const list = el('ul', 'plain-list');
      for (const { group, members } of member) {
        const item = el('li');
        item.append(
          copyLine('group:' + group.name),
          el('span', 'note', ' ' + (STRATEGY_LABELS[group.strategy] || group.strategy) + ' · as ' + members.map((entry) => entry.model).join(', '))
        );
        list.append(item);
      }
      routingBox.append(el('span', 'note', 'Member of:'), list);
    } else {
      routingBox.append(el('p', 'note', 'Not in any group.'));
    }
  }
  const pins = el('ul', 'plain-list pin-list');
  for (const model of record.models || []) {
    const item = el('li');
    item.append(copyLine('key:' + record.id + '/' + model, 'Copy the model string that pins this key and model'));
    pins.append(item);
  }
  routingBox.append(
    el('span', 'note', 'To send a request to this key only, a client asks for:'),
    pins
  );
  sections.push(drawerSection('Routing', routingBox));

  const idLine = copyLine(record.id, 'Copy the key id');
  sections.push(
    drawerSection(
      'Details',
      factList([
        ['Id', idLine],
        ['Provider', providerName(record.provider)],
        ['Endpoint', record.base_url || DEFAULT_ENDPOINTS[record.provider] || 'provider default'],
        ['Key hint', record.key_hint],
        ['Models', plural((record.models || []).length, 'model')],
        ['Last modified by', record.last_modified_by ? shortId(record.last_modified_by) : null],
      ])
    )
  );
  return sections;
}

function keySettingsTab(data) {
  /* Edits not saved yet survive a tab switch and the auto-refresh. */
  if (drawerState.dirty && drawerState.editing) {
    return drawerState.editing;
  }
  const status = drawerState.status;
  const save = el('button', 'primary', 'Save changes');
  save.type = 'submit';
  save.setAttribute('form', 'edit-key-form');
  const discard = button('Discard changes', 'ghost', () => {
    drawerState.dirty = false;
    drawerState.editing = null;
    status.report('', 'ok');
    drawDrawerTab();
  });
  /* Saved: the edits are no longer pending, and the reload that follows every key
     change redraws this tab from the server's answer. */
  const form = buildEditForm(data.record, { status, primaryButton: save }, () => {
    drawerState.dirty = false;
    drawerState.editing = null;
  });
  const markDirty = () => {
    drawerState.dirty = true;
  };
  form.addEventListener('input', markDirty);
  form.addEventListener('change', markDirty);
  const foot = el('div', 'drawer-form-foot');
  foot.append(discard, save);
  const box = el('div', 'stack');
  box.append(form, foot);
  drawerState.editing = box;
  return box;
}

async function keyErrorsTab(data) {
  const id = data.record.id;
  const [events, calls] = await Promise.allSettled([
    apiFetch(eventsPath(null, id)),
    apiFetch(CALLS_PATH + '?limit=200&key_id=' + encodeURIComponent(id)),
  ]);
  for (const result of [events, calls]) {
    if (result.status === 'rejected' && result.reason instanceof SignedOut) {
      throw result.reason;
    }
  }
  const names = failoverKeyNames();
  const sections = [];

  /* Every call that tried this key, with this key's own tries in it. */
  const callsBox = el('div', 'stack-tight');
  const onlyFailed = el('input');
  onlyFailed.type = 'checkbox';
  onlyFailed.checked = drawerState.onlyFailed;
  const list = el('div');
  const drawCalls = () => {
    if (calls.status === 'rejected') {
      list.replaceChildren(el('p', 'note', 'Recent calls could not be loaded: ' + calls.reason.message));
      return;
    }
    const rows = [];
    for (const call of calls.value.data || []) {
      const tries = (call.attempts || []).filter((attempt) => attempt.key_id === id);
      if (onlyFailed.checked && !tries.some((attempt) => attempt.ok === false)) {
        continue;
      }
      rows.push({ call, tries });
    }
    list.replaceChildren(
      dataTable(
        [
          { label: 'When', cell: (row) => liveWhen(row.call.t0) },
          { label: 'User', cell: (row) => userLink(row.call.account_id, accountLabel(row.call.account_id)) },
          { label: 'Asked for', cell: (row) => row.call.requested || row.call.model },
          {
            label: 'This key’s tries',
            cell: (row) => {
              const box = el('div', 'stack-tight');
              for (const attempt of row.tries) {
                const ok = attempt.ok === true;
                const text =
                  (ok ? '✓ ' : '✗ ') + (attempt.model || '') +
                  (ok ? '' : ' · ' + (attempt.status_code || 'no answer') + (attempt.classification ? ' ' + attempt.classification : '')) +
                  (attempt.reason ? ' · ' + attempt.reason : '');
                const line = el('span', ok ? 'note' : 'try-failed', text);
                if (attempt.detail) {
                  line.title = attempt.detail;
                }
                box.append(line);
              }
              return box;
            },
          },
          {
            label: 'Result',
            cell: (row) => {
              const good = row.call.status_code < 400;
              return el('span', 'badge badge--' + (good ? 'active' : 'exhausted'), String(row.call.status_code) + (good ? '' : ' ' + (row.call.outcome || '')));
            },
          },
        ],
        rows,
        onlyFailed.checked ? 'No failed try on this key among its recent calls.' : 'No recent call used this key.'
      )
    );
  };
  onlyFailed.addEventListener('change', () => {
    drawerState.onlyFailed = onlyFailed.checked;
    drawCalls();
  });
  drawCalls();
  callsBox.append(labelled('Only calls where this key failed', onlyFailed), list);
  sections.push(drawerSection('Recent calls through this key', callsBox));

  sections.push(
    drawerSection(
      'Failover events',
      events.status === 'rejected'
        ? el('p', 'note', 'Failover events could not be loaded: ' + events.reason.message)
        : dataTable(
            [
              { label: 'When', cell: (event) => formatEventTime(event.ts) },
              { label: 'Outcome', cell: (event) => el('span', 'badge badge--' + (OUTCOME_TONES[event.outcome] || 'suspended'), event.outcome) },
              { label: 'Model', cell: (event) => event.model },
              {
                label: 'From → to',
                cell: (event) => {
                  const line = el('div', 'cell-line');
                  const name = (keyId) => (keyId === id ? el('strong', null, 'this key') : keyLink(keyId, failoverKeyName(keyId, names)));
                  line.append(name(event.source_key_id));
                  if (event.target_key_id && event.target_key_id !== event.source_key_id) {
                    line.append(el('span', 'note', '→'), name(event.target_key_id));
                  }
                  return line;
                },
              },
              { label: 'Status', cell: (event) => String(event.status) },
              { label: 'Tries', cell: (event) => String(event.attempts) },
            ],
            events.value.events || [],
            'No failover involved this key.'
          )
    )
  );
  return sections;
}

async function keyPerformanceTab(data, box) {
  const id = data.record.id;
  const range = pairSelect([['1', 'Today'], ['7', 'Last 7 days'], ['30', 'Last 30 days']], drawerState.perfDays);
  range.addEventListener('change', () => {
    drawerState.perfDays = range.value;
    drawDrawerTab();
  });
  const tools = el('div', 'filters');
  tools.append(labelled('Range', range));
  const stats = await apiFetch(STATS_PATH + '?days=' + encodeURIComponent(drawerState.perfDays));
  const row = (stats.keys || []).find((entry) => entry.key_id === id);
  if (!row) {
    return [tools, el('p', 'note', 'This key served no traffic in this range.')];
  }
  const summary = el('div', 'summary drawer-summary');
  summary.append(
    kpiCard('Requests', fmtCompact(row.requests), plural(row.days.length, 'day')),
    kpiCard('Tokens', fmtCompact(row.prompt_tokens + row.completion_tokens), ''),
    kpiCard('Failed tries', fmtCompact(row.failed_tries), fmtPct(row.failure_rate) + ' of tries'),
    kpiCard('Latency p95', fmtMs(row.p95_ms), ''),
    kpiCard('Runs out in', keyForecast(row, data.util), data.util && data.util.remaining !== null && data.util.remaining !== undefined ? NUMBER_FORMAT.format(data.util.remaining) + ' requests left' : 'no request cap')
  );
  const labels = row.days.map((day) => String(day.day).slice(5));
  return [
    tools,
    summary,
    drawerSection('Requests per day', trendChart(labels, [{ label: 'Requests', values: row.days.map((day) => day.requests) }], { kind: 'bar', height: 140 })),
  ];
}

const KEY_TAB_DRAWERS = {
  status: keyStatusTab,
  settings: keySettingsTab,
  errors: keyErrorsTab,
  performance: keyPerformanceTab,
};

/* -- user drawer ------------------------------------------------------------------ */

function openUserDrawer(id, tab) {
  if (!id) {
    return;
  }
  if (els.modal.open) {
    closeModal();
  }
  if (drawerOpen() && drawerState.kind === 'user' && drawerState.id === id) {
    if (tab) {
      selectDrawerTab(tab);
    }
    return;
  }
  const open = () => {
    mountDrawer('user', id, USER_DRAWER_TABS, tab || 'overview');
    drawerHash('user', id);
    repaintSelection('user');
    loadDrawer(false);
  };
  if (drawerOpen() && drawerState.dirty) {
    closeDrawer().then((closed) => closed && open());
    return;
  }
  open();
}

async function loadUserDrawerData(id) {
  const [stats] = await Promise.all([
    apiFetch('/operator/v1/accounts/' + encodeURIComponent(id) + '/stats?days=30'),
    loadAccountNames().catch(() => null),
  ]);
  return { stats };
}

function paintUserHead(data) {
  const stats = data.stats;
  const parts = drawerState.parts;
  const account = { id: stats.account_id, display_name: stats.display_name, status: stats.status };
  parts.title.textContent = stats.display_name || '(unnamed user)';
  const line = el('div', 'cell-line');
  const disabled = stats.status === 'disabled';
  line.append(
    el('span', 'badge badge--' + (disabled ? 'suspended' : 'active'), disabled ? 'Disabled' : stats.status === 'active' ? 'Active' : stats.status),
    el('span', 'note', 'since ' + formatDate(stats.created_at)),
    el('span', 'cell-id', shortId(stats.account_id))
  );
  line.lastChild.title = stats.account_id;
  parts.subtitle.replaceChildren(line);

  const status = drawerState.status;
  const toggle = button(disabled ? 'Enable' : 'Disable', 'ghost btn-sm', () => setAccountEnabled(account, disabled, status));
  toggle.title = disabled ? 'Let this user’s keys authenticate again' : 'Block this user’s keys';
  const allRequests = button('All requests', 'ghost btn-sm', () => {
    requests.accountId = stats.account_id;
    requests.pager.page = 1;
    closeDrawer({ force: true });
    window.location.hash = '#/requests';
  });
  allRequests.title = 'Open the Requests page filtered to this user';
  const remove = button('Delete', 'ghost btn-sm danger', () => deleteAccount(account, status));
  const actions = [toggle, allRequests, remove];
  if (currentPage.id !== 'users') {
    const page = el('a', 'ghost btn-sm drawer-page-link', 'Open in Users');
    page.href = '#/users/' + encodeURIComponent(stats.account_id);
    actions.unshift(page);
  }
  parts.actions.replaceChildren(...actions);
}

function userOverviewTab(data) {
  const stats = data.stats;
  const t = stats.totals;
  const errors = t.errors_4xx + t.errors_5xx;
  const summary = el('div', 'summary drawer-summary');
  summary.append(
    kpiCard('Requests (30d)', fmtCompact(t.requests), 'last used ' + (stats.last_used_at ? formatDate(stats.last_used_at) : 'never')),
    kpiCard('Tokens (30d)', fmtCompact(t.prompt_tokens + t.completion_tokens), plural(stats.models.length, 'model')),
    kpiCard(
      'Error rate',
      handledOf(t) ? fmtPct(errors / handledOf(t)) : '—',
      NUMBER_FORMAT.format(errors) + ' failed · ' + NUMBER_FORMAT.format(t.throttled || 0) + ' throttled'
    ),
    kpiCard('Latency p95', fmtMs(t.p95_ms || null), ''),
    kpiCard('Est. cost (30d)', stats.cost.total ? fmtMoney(stats.cost.total, stats.cost.currency) : '—', stats.cost.unpriced_tokens ? 'some models unpriced' : ''),
    kpiCard('Sessions / keys', stats.session_count + ' / ' + stats.key_count, '')
  );

  const cap = stats.cap;
  const capBox = el('div', 'stack-tight');
  if (cap.daily_cap) {
    const line = el('div', 'pool-strip');
    line.append(
      el('span', null, 'Today: ' + NUMBER_FORMAT.format(cap.used_today) + ' of ' + NUMBER_FORMAT.format(cap.daily_cap) + ' (' + cap.pct + '%)'),
      meter(Math.min(100, cap.pct))
    );
    capBox.append(line, el('p', 'note', 'The default daily cap. An override set today is not reflected here.'));
  } else {
    capBox.append(el('p', 'note', 'No default daily cap is configured. Today: ' + plural(cap.used_today, 'request') + '.'));
  }
  const capInput = el('input');
  capInput.type = 'number';
  capInput.min = '1';
  capInput.max = '10000000';
  capInput.placeholder = 'requests';
  const setCap = button('Set for today', 'ghost btn-sm', () => {
    const value = Number(capInput.value);
    if (!Number.isInteger(value) || value < 1) {
      drawerState.status.report('Enter a whole number of requests.', 'error');
      return;
    }
    drawerState.status.run(
      () =>
        apiFetch(accountStatusPath(stats.account_id, 'daily-cap'), {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ daily_cap: value }),
        }),
      (result) => {
        capInput.value = '';
        drawerState.status.report('Cap set to ' + NUMBER_FORMAT.format(result.daily_cap) + ' until ' + formatDate(result.expires_at) + '.', 'ok');
      }
    );
  });
  const override = el('div', 'filters');
  override.append(labelled('Override today’s cap', capInput), setCap);
  capBox.append(override, el('p', 'note', 'Lasts until the next UTC midnight, then the default applies again.'));

  return [
    summary,
    drawerSection('Daily cap', capBox),
    drawerSection('Requests per day', trafficCharts(stats.daily.map((day) => day.day.slice(5)), stats.daily)),
    drawerSection(
      'Models used',
      dataTable(
        [
          { label: 'Provider', cell: (row) => providerName(row.provider) },
          { label: 'Model', cell: (row) => row.model },
          { label: 'Requests', cell: (row) => tokens(row.requests) },
          { label: 'Tokens', cell: (row) => tokens(row.total_tokens) },
        ],
        stats.models,
        'No usage in the last 30 days.'
      )
    ),
  ];
}

async function userKeysTab(data) {
  const keys = await apiFetch(accountKeysPath(data.stats.account_id));
  return dataTable(
    [
      { label: 'Prefix', cell: (key) => key.prefix },
      { label: 'Status', cell: (key) => el('span', 'badge badge--' + (key.status === 'active' ? 'active' : 'suspended'), key.status) },
      { label: 'Created', cell: (key) => formatDate(key.created_at) },
      { label: 'Last used', cell: (key) => (key.last_used_at ? formatDate(key.last_used_at) : 'Never') },
    ],
    keys,
    'This account has no keys.'
  );
}

async function userSessionsTab(data) {
  const body = await apiFetch(accountSessionsPath(data.stats.account_id));
  return [
    el('p', 'note', plural(body.data.length, 'live session') + '. Conversation content is not shown here.'),
    dataTable(
      [
        { label: 'Session', cell: (row) => idCell(shortId(row.id), row.id) },
        { label: 'Last active', cell: (row) => formatDate(row.updated_at) },
        { label: 'Turns', cell: (row) => tokens(row.turn_count) },
        { label: 'Tokens', cell: (row) => tokens((row.prompt_tokens || 0) + (row.completion_tokens || 0)) },
        { label: 'Last model', cell: (row) => row.last_model },
      ],
      body.data,
      'No live session. Sessions expire after a period of inactivity.'
    ),
  ];
}

async function userRequestsTab(data) {
  const body = await apiFetch(REQUESTS_PATH + '?limit=50&account_id=' + encodeURIComponent(data.stats.account_id));
  return dataTable(
    [
      { label: 'Time', cell: (row) => formatDate(row.timestamp) },
      { label: 'Model', cell: (row) => row.model },
      { label: 'Provider', cell: (row) => (row.provider ? providerName(row.provider) : null) },
      { label: 'Outcome', cell: (row) => outcomeBadge(row.outcome) },
      { label: 'Latency', cell: (row) => fmtMs(row.latency_ms) },
      { label: 'Failed tries', cell: (row) => failureSummary(row.failures) },
      { label: '', cell: (row) => button('Details', 'ghost btn-sm', () => showRequestDetail(row)) },
    ],
    body.data,
    'No recent requests.'
  );
}

const USER_TAB_DRAWERS = {
  overview: userOverviewTab,
  keys: userKeysTab,
  sessions: userSessionsTab,
  requests: userRequestsTab,
};
