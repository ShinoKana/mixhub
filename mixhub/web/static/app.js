'use strict';
// The session list and the conversation reader. Loaded after settings.js and markdown.js. The page only looks:
// its two writes are a session's pin and its name.
const labels = {claude: 'Claude', codex: 'Codex', opencode: 'OpenCode', agy: 'Gemini', deepseek: 'DeepSeek'};
const PROVIDER_TOOLTIPS = {claude: 'Claude Code', codex: 'OpenAI Codex CLI', agy: 'Gemini (Antigravity)', opencode: 'OpenCode'};
const BRAND_COLORS = {claude: '#D78787', codex: '#DDD6FE', agy: '#9B72CB', opencode: '#B7B1B1', deepseek: '#00afff'};
const state = {sessions: [], activeSession: null, sidebarCollapsed: false, filter: {tool: 'all', query: '', showTemp: false}, lastError: null};
let messages = [], rendered = [], userTurns = [], activeTurnIdx = -1, matches = [], matchIndex = -1;
let selectedKey = '', limit = 60, readSequence = 0, listSequence = 0, loading = false, toastTimer, searchTimer, listDrawn = '';

const key = s => s.tool + ':' + s.id;
const endpoint = s => '/api/sessions/' + s.tool + '/' + encodeURIComponent(s.id);

function make(tag, className = '', text = '') {
  const el = document.createElement(tag); el.className = className; el.textContent = text;
  return el;
}
function button(text, fn, className = '', title = '') {
  const el = make('button', className, text); el.type = 'button';
  if (title) {el.title = title; el.setAttribute('aria-label', title);}
  el.addEventListener('click', async event => {
    event.stopPropagation(); el.disabled = true;
    try {await fn(event);} catch (error) {failed(error);} finally {el.disabled = false;}
  });
  return el;
}
const brandSVG = tool => '<svg class="brand-svg" aria-hidden="true"><use href="#brand-' + tool + '"/></svg>';
// The agent's mark; a session relayed between agents gets a diamond in the last two agents' colors.
function badgeElement(s) {
  const el = make('span', 'badge ' + s.tool), chain = s.handoffChain || [];
  if (chain.length < 2) {el.innerHTML = brandSVG(s.tool); return el;}
  const [prev, cur] = chain.slice(-2).map(tool => (Object.hasOwn(BRAND_COLORS, tool) ? tool : 'claude'));
  el.className = 'badge badge-stack';
  el.title = t('web.relay_chain', {chain: chain.map(tool => labels[tool] || tool).join(' → ')});
  el.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path fill="' + BRAND_COLORS[prev] + '" d="M12 2V22L2 12Z"/><path fill="' + BRAND_COLORS[cur] + '" d="M12 2L22 12L12 22Z"/></svg>';
  return el;
}
function relative(value) {
  if (!value) return '';
  const seconds = Math.max(0, Date.now() / 1000 - value);
  if (seconds < 60) return t('web.age.now');
  if (seconds < 3600) return t('web.age.m', {n: Math.floor(seconds / 60)});
  if (seconds < 86400) return t('web.age.h', {n: Math.floor(seconds / 3600)});
  return t('web.age.d', {n: Math.floor(seconds / 86400)});
}
const shortPath = raw => String(raw || '').trim().replace(/^\/private\/(tmp|var)\b/, '/$1').replace(/^\/(?:Users|home)\/[^/]+/, '~');
function projectLabel(cwd) {
  const path = shortPath(cwd);
  if (!path || path === '~' || path === '/' || path === 'local' || path.startsWith('/tmp') || path.startsWith('/var')) return '';
  if (/^~\/\.(?:claude|gemini|codex)(?:\/|$)/.test(path)) return path.endsWith('/memory') ? 'memory' : '';
  const segments = path.replace(/^(?:~\/|\/)/, '').split('/').filter(Boolean);
  const containers = new Set(['Downloads', 'Desktop', 'Documents', 'Movies', 'projects', 'repos', 'code', 'work', 'M1', 'M2']);
  while (segments.length && containers.has(segments[0])) segments.shift();
  return segments.slice(-2).join('/').replace(/~/g, '');
}
function notify(text, error = false) {
  $('toast').textContent = text; $('toast').classList.toggle('error', error); $('toast').hidden = false;
  clearTimeout(toastTimer); toastTimer = setTimeout(() => {$('toast').hidden = true;}, error ? 9000 : 3500);
}
function failed(error) {state.lastError = String(error.message || error); notify(state.lastError, true);}
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  const data = await response.json();
  if (!response.ok || data?.ok === false) throw new Error(data?.message || data?.error || t('web.request_failed', {status: response.status}));
  return data;
}
async function copy(text) {
  try {await navigator.clipboard.writeText(text);}
  catch (_) {
    const input = document.createElement('textarea'); input.value = text; document.body.append(input); input.select();
    const ok = document.execCommand('copy'); input.remove(); if (!ok) throw new Error(t('web.clipboard_denied'));
  }
  notify(t('web.copied'));
}

// --- session list ---

function filtered() {
  const {tool, query} = state.filter, q = query.trim().toLocaleLowerCase();
  const matchesTool = s => tool === 'all' || (tool === 'live' ? s.isLive : tool === 'deepseek' ? s.deepseek : s.tool === tool);
  return state.sessions.filter(s => matchesTool(s) && (!q || [s.title, s.lastPrompt, s.firstPrompt, s.cwd, s.id].join(' ').toLocaleLowerCase().includes(q)));
}
// Working, waiting for you, and unread come from the server, by the terminal sidebar's rules. The open session is
// being read right now, so it isn't marked unread here.
function rowState(s) {
  return key(s) === selectedKey && ['unread', 'failed'].includes(s.state) ? 'seen' : s.state;
}
function stateMark(s) {
  const row = rowState(s), mark = make('span', 'state-mark');
  mark.dataset.state = row;
  if (row === 'seen') return mark;
  mark.title = t('web.state.' + row); mark.setAttribute('role', 'img'); mark.setAttribute('aria-label', mark.title);
  if (row === 'wait_input') mark.textContent = t('web.state.wait_short');
  return mark;
}
function startRename(s, titleNode) {
  const input = make('input', 'card-title-input'); input.value = s.title; input.maxLength = 200; input.setAttribute('aria-label', t('web.session_title'));
  titleNode.replaceChildren(input); input.focus(); input.select(); let finished = false;
  async function finish(save) {
    if (finished) return; finished = true;
    titleNode.textContent = s.title;
    if (save && input.value.trim() !== s.title) {
      try {await api(endpoint(s) + '/rename', {title: input.value}); await refresh(); notify(t('web.title_saved'));}
      catch (error) {failed(error);}
    }
    renderList();
  }
  input.addEventListener('click', event => event.stopPropagation());
  input.addEventListener('keydown', event => {
    event.stopPropagation();
    if (event.key === 'Enter' && !event.isComposing) {event.preventDefault(); finish(true);}
    if (event.key === 'Escape') finish(false);
  });
  input.addEventListener('blur', () => finish(true));
}
function card(s) {
  const el = make('article', 'session-card' + (key(s) === selectedKey ? ' selected' : ''));
  el.dataset.key = key(s); el.dataset.state = rowState(s); el.tabIndex = 0; el.setAttribute('aria-label', s.title);
  const title = make('div', 'card-title', s.title); title.title = s.title;
  const side = make('div', 'card-side'); side.append(stateMark(s), make('span', 'card-time', relative(s.updatedAt)));
  const actions = make('div', 'card-actions');
  actions.append(
    button('✎', () => startRename(s, title), 'icon', t('web.edit_title')),
    button(s.pinned ? '★' : '☆', async () => {await api(endpoint(s) + '/pin', {pinned: !s.pinned}); await refresh();}, 'icon', t(s.pinned ? 'web.unpin' : 'web.pin')));
  const project = make('div', 'card-cwd', projectLabel(s.cwd)); project.title = s.cwd || '';
  el.append(badgeElement(s), title, side, project, actions);
  const prompt = state.filter.query.trim() && (s.lastPrompt || s.firstPrompt);
  if (prompt) el.append(make('div', 'card-preview', prompt));
  el.addEventListener('click', () => openSession(s));
  el.addEventListener('keydown', event => {if (event.target === el && (event.key === 'Enter' || event.key === ' ')) {event.preventDefault(); openSession(s);}});
  return el;
}
const renaming = () => $('session-list').querySelector('.card-title-input');
function renderList() {
  if (renaming()) return;
  const visible = filtered(), rows = [];
  $('visible-count').textContent = String(visible.length);
  for (const section of ['pinned', 'active', 'recent']) {
    const list = visible.filter(s => s.section === section);
    if (!list.length) continue;
    const heading = make('div', 'group-title'); heading.append(make('span', '', t('web.group.' + section)), make('span', 'group-count', String(list.length)));
    rows.push(heading, ...list.slice(0, limit).map(card));
    if (list.length > limit) rows.push(button(t('web.list.more', {n: list.length - limit}), () => {limit += 60; renderList();}, 'load-more'));
  }
  if (!visible.length) rows.push(make('div', 'list-empty', t('web.list.empty')));
  $('session-list').replaceChildren(...rows);
  renderWelcome();
}
function renderWelcome() {
  const waiting = s => Number(s.state === 'wait_input');
  $('welcome-recent').replaceChildren(...[...state.sessions].sort((a, b) => waiting(b) - waiting(a) || (b.updatedAt || 0) - (a.updatedAt || 0)).slice(0, 5).map(s => {
    const row = button('', () => openSession(s), 'welcome-recent-item', s.title);
    row.append(badgeElement(s), make('span', 'wr-title', s.title), make('span', 'wr-proj', projectLabel(s.cwd)), stateMark(s), make('span', 'wr-time', relative(s.updatedAt)));
    return row;
  }));
  $('overview').replaceChildren(...['claude', 'codex', 'opencode', 'agy'].map(tool => {
    const count = state.sessions.filter(s => s.tool === tool).length;
    if (!count) return null;  // agents with no sessions on this machine get no tile
    const tile = button('', () => setFilter(tool), '', PROVIDER_TOOLTIPS[tool]);
    tile.innerHTML = brandSVG(tool);
    tile.append(make('span', '', labels[tool]), make('b', '', String(count)));
    return tile;
  }).filter(Boolean));
}
function setFilter(tool) {
  state.filter.tool = tool; limit = 60;
  document.querySelectorAll('[data-filter]').forEach(el => {
    el.classList.toggle('active', el.dataset.filter === tool);
    el.setAttribute('aria-pressed', String(el.dataset.filter === tool));
  });
  showMoreFilters(false); renderList();
}
function toggleSidebar(collapsed = !state.sidebarCollapsed) {
  state.sidebarCollapsed = collapsed;
  $('app').classList.toggle('collapsed', collapsed);
  $('collapse').title = t(collapsed ? 'web.sidebar.expand' : 'web.sidebar.collapse') + ' (⌘B)';
  $('collapse').setAttribute('aria-label', $('collapse').title);
  $('collapse').setAttribute('aria-expanded', String(!collapsed));
  localStorage.setItem('hub.sidebarCollapsed', String(collapsed));
}

// --- usage: quota per agent, then one line per machine ---

// Used, as in the sidebar: a dash where there is no data.
async function refreshQuota() {
  let items = [];
  try {items = (await api('/api/quota')).items || [];} catch (_) {}
  const used = rem => (typeof rem === 'number' ? Math.max(0, Math.min(100, 100 - rem)) + '%' : '–');
  const cell = (tag, rem, reset) => {
    const el = make('span', 'q-cell'); el.append(make('i', '', tag), make('b', '', used(rem)), make('small', '', reset || ''));
    return el;
  };
  $('quota').replaceChildren(...[['cc', 'claude'], ['cx', 'codex'], ['agy', 'agy']].map(([id, tool]) => {
    const it = items.find(item => item.key === id) || {}, row = make('div', 'quota-item'), icon = make('span', 'mini ' + tool);
    row.title = t('web.quota.item_title', {name: PROVIDER_TOOLTIPS[tool]}); icon.innerHTML = brandSVG(tool);
    row.append(icon, make('span', 'q-name', labels[tool]), cell('5h', it.rem_5h, it.reset_5h), cell(t('web.quota.wk'), it.rem_wk, it.reset_wk));
    return row;
  }));
}
function renderMachines(list) {
  const gib = (mib, digits) => (mib / 1024).toFixed(digits);
  const age = sec => (sec == null ? '' : sec < 90 ? Math.max(1, sec) + 's' : sec < 5400 ? Math.round(sec / 60) + 'm' : Math.round(sec / 3600) + 'h');
  const problems = {connecting: 'web.machine.connecting', nodata: 'web.machine.no_data', retry: 'web.machine.retry', stale: 'web.machine.stale', offline: 'web.machine.offline'};
  $('machines').replaceChildren(...(list || []).map(m => {
    const row = make('div', 'machine-row'), cpu = make('span', 'm-cpu'), mem = make('span', 'm-mem');
    if (m.status === 'ok') {
      cpu.textContent = m.cpuPercent == null ? '--%' : m.cpuPercent + '%';
      const [mark, level, warning] = {1: ['', 'p1'], 2: ['!', 'p2', 'web.machine.pressure_warn'], 4: ['!!', 'p4', 'web.machine.pressure_critical']}[m.pressure] || ['?', 'px', 'web.machine.pressure_unknown'];
      mem.textContent = (m.memoryUsedMiB != null && m.memoryTotalMiB ? gib(m.memoryUsedMiB, 1) + '/' + gib(m.memoryTotalMiB, 0) + 'G' : '--') + mark;
      mem.classList.add(level);
      if (warning) mem.title = t(warning);
    } else {
      mem.textContent = problems[m.status] ? t(problems[m.status], {age: age(m.ageSec)}) : ''; mem.classList.add('px');
    }
    row.append(make('span', 'm-name', m.local ? t('web.machine.local') : m.name), cpu, mem);
    return row;
  }));
}

async function refresh() {
  const seq = ++listSequence;
  const data = await api('/api/sessions' + (state.filter.showTemp ? '?show_temp=1' : '')); if (seq !== listSequence) return;
  state.sessions = data.sessions; state.lastError = null;
  showHost(data.host);
  $('live-stats').textContent = t('web.live_count', {n: data.counts.live});  // sessions, not processes
  const mb = data.counts.liveMemoryMB || 0;
  $('live-stats').title = mb > 0 ? t('web.live_mem_title', {mem: mb >= 1024 ? (mb / 1024).toFixed(1) + ' GB' : Math.round(mb) + ' MB'}) : '';
  renderMachines(data.machines);
  $('source-warning').hidden = !data.warnings.length; $('source-warning').textContent = data.warnings.join('  ');
  // Rebuilding a hundred rows every 5 s makes a phone stutter: only when something in them, or an age, changed
  const drawn = JSON.stringify([data.sessions, Math.floor(Date.now() / 60000)]);
  if (drawn !== listDrawn) {listDrawn = drawn; renderList();}
  const shown = state.activeSession, current = shown && data.sessions.find(s => key(s) === selectedKey);
  if (!current) return;
  const scroller = $('transcript'), atEnd = scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
  const changed = !loading && current.updatedAt !== shown.updatedAt;
  state.activeSession = {...current, messageCount: shown.messageCount, resumeCommand: shown.resumeCommand, more: shown.more}; renderHeader();
  // A new reply in the open session: follow it, unless you scrolled up to read or are searching the transcript
  if (changed && atEnd && !$('transcript-query').value) select(state.activeSession, {follow: true}).catch(failed);
}

// --- conversation ---

function renderHeader() {
  const s = state.activeSession;
  $('reader-badge').replaceChildren(badgeElement(s));
  $('reader-title').textContent = $('reader-title').title = s.title;
  $('reader-meta').textContent = [shortPath(s.cwd), loading ? t('web.loading') : s.more ? '' : t('web.msgs', {n: s.messageCount}), [s.model, s.reasoningEffort].filter(Boolean).join(' ')].filter(Boolean).join(' · ');
  $('reply-link').hidden = !s.replyUrl; $('reply-link').href = s.replyUrl || '';
  $('copy-resume').hidden = !s.resumeCommand;
}
function renderEntry(entry, index) {
  let el;
  if (entry.role === 'tool' || entry.role === 'thinking') {
    el = make('details', 'tool-details');
    const summary = make('summary');
    summary.append(make('span', 'tool-name', entry.role === 'thinking' ? t('web.tool.thinking') : entry.name || t('web.tool.tool')));
    if (entry.role === 'tool') summary.append(make('span', 'tool-kind', t(entry.kind === 'tool_result' ? 'web.tool.result' : 'web.tool.call')));
    summary.append(make('span', 'tool-snippet', entry.text.replace(/\s+/g, ' ').slice(0, 100)));
    el.append(summary);
    el.addEventListener('toggle', () => {
      if (!el.open || el.querySelector('pre')) return;
      const pre = make('pre', '', entry.text), query = $('transcript-query').value.trim(); el.append(pre);
      if (query) highlightElement(pre, query);
    });
    if (entry.sourceTruncated) el.append(make('p', 'source-note', t('web.source_truncated')));
  } else {
    el = make('article', 'message ' + entry.role);
    const user = entry.role === 'user', tool = state.activeSession.tool;
    const time = entry.timestamp && !Number.isNaN(Date.parse(entry.timestamp)) ? new Date(entry.timestamp).toLocaleTimeString([], {hour: '2-digit', minute: '2-digit'}) : '';
    el.innerHTML = '<div class="message-label"><span class="avatar">' + (user ? 'U' : brandSVG(tool)) + '</span><strong>' + escapeHTML(user ? t('web.role.user') : labels[tool]) + '</strong><span>' + escapeHTML(time) + '</span></div><div class="message-body">' + markdown(entry.text) + '</div>';
  }
  el.dataset.index = index; return el;
}
// A run of tool calls, results and thinking between two messages, folded into one collapsed row.
function toolGroup() {
  const el = make('details', 'tool-group'), title = make('span', 'tool-name'), snippet = make('span', 'tool-snippet'), names = new Map();
  const summary = make('summary'); summary.append(title, snippet); el.append(summary);
  let steps = 0;
  return {el, add(entry, child) {
    child.toolGroup = el; el.append(child);
    if (entry.kind === 'tool_result') return;
    const name = entry.role === 'thinking' ? t('web.tool.thinking') : entry.name || t('web.tool.tool');
    names.set(name, (names.get(name) || 0) + 1); steps++;
    title.textContent = steps === 1 ? t('web.tool.step') : t('web.tool.steps', {n: steps});
    snippet.textContent = [...names].map(([n, c]) => n + (c > 1 ? ' ×' + c : '')).join(' · ');
  }};
}
function buildTurnRail() {
  userTurns = [];
  messages.forEach((m, msgIdx) => {if (m.role === 'user' && m.text.trim()) userTurns.push({msgIdx, text: m.text.replace(/\s+/g, ' ').trim()});});
  const last = Math.max(1, messages.length - 1);
  $('turn-rail').replaceChildren(...userTurns.map((turn, n) => {
    const tick = make('div', 'turn-tick', '─');
    tick.style.top = (turn.msgIdx / last * 92 + 4).toFixed(1) + '%';
    tick.title = t('web.turn.tick', {n: n + 1, total: userTurns.length, text: turn.text.slice(0, 80)});
    tick.addEventListener('click', () => jumpToTurn(n));
    return tick;
  }));
  updateTurn();
}
// The turn on screen: named in the bar above the transcript and marked on the rail.
function updateTurn() {
  $('sticky-prompt-bar').hidden = !userTurns.length;
  if (!userTurns.length) return;
  const line = $('transcript').scrollTop + 60;
  activeTurnIdx = Math.max(0, userTurns.findLastIndex(turn => rendered[turn.msgIdx].offsetTop <= line));
  $('sticky-turn-badge').textContent = (activeTurnIdx + 1) + '/' + userTurns.length;
  $('sticky-turn-text').textContent = userTurns[activeTurnIdx].text;
  [...$('turn-rail').children].forEach((tick, n) => {
    tick.classList.toggle('active', n === activeTurnIdx);
    tick.textContent = n === activeTurnIdx ? '━' : '─';
  });
}
function jumpToTurn(n) {
  if (!userTurns.length) return;
  rendered[userTurns[Math.max(0, Math.min(userTurns.length - 1, n))].msgIdx].scrollIntoView({block: 'start'});
  updateTurn();
}
// `follow`: reload the open session for a new reply, without the loading placeholder. `tail`: how much of its end to
// read (as the server says), when more than the usual piece was asked for with "Load earlier".
async function select(session, {follow = false, tail = 0} = {}) {
  const seq = ++readSequence, before = follow ? state.activeSession : {}, scroller = $('transcript');
  const fromEnd = tail ? scroller.scrollHeight - scroller.scrollTop : 0;
  selectedKey = key(session); loading = true;
  state.activeSession = {...session, messageCount: before.messageCount || 0, resumeCommand: before.resumeCommand, more: before.more};
  if (!follow) {
    messages = []; rendered = []; $('transcript-query').value = ''; searchTranscript(); buildTurnRail();
    $('messages').replaceChildren(make('div', 'transcript-empty', t('web.transcript.loading')));
  }
  $('app').dataset.view = 'reader'; $('welcome').hidden = true; $('reader').hidden = false;
  renderHeader(); renderList();
  localStorage.setItem('hub.selected', selectedKey);
  try {
    const data = await api(endpoint(session) + (tail ? '?tail=' + tail : '')); if (seq !== readSequence) return;
    messages = data.messages; rendered = []; loading = false; state.activeSession = {...data.session, messageCount: data.messageCount, more: data.more};
    const container = $('messages'); container.replaceChildren();
    if (data.more) container.append(button(t('web.transcript.earlier'), () => select(state.activeSession, {follow: true, tail: data.tail * 4}).catch(failed), 'load-more'));
    let group = null, speaker = '';  // the agent's name shows once per reply, however many tool runs split it
    for (let start = 0; start < messages.length; start += 80) {
      if (seq !== readSequence) return;
      const fragment = document.createDocumentFragment();
      for (let i = start; i < Math.min(start + 80, messages.length); i++) {
        const m = messages[i];
        if (m.role === 'thinking' && !m.text.trim()) {rendered.push(null); continue;}
        const el = renderEntry(m, i); rendered.push(el);
        if (el.tagName !== 'DETAILS') {
          if (m.role === 'assistant' && speaker === 'assistant') el.classList.add('continued');
          speaker = m.role; group = null; fragment.append(el); continue;
        }
        if (!group) {group = toolGroup(); fragment.append(group.el);}
        group.add(m, el);
      }
      container.append(fragment); if (messages.length > 80) await new Promise(resolve => setTimeout(resolve, 0));
    }
    if (seq !== readSequence) return;
    if (!messages.length) container.append(make('div', 'transcript-empty', t('web.transcript.none')));
    else if (!data.more) container.append(make('div', 'history-end', t('web.transcript.count', {n: messages.length})));
    renderHeader(); scroller.scrollTop = scroller.scrollHeight - fromEnd; buildTurnRail(); state.lastError = null;  // the latest turn, as in the terminal
  } catch (error) {if (seq !== readSequence) return; loading = false; $('messages').textContent = t('web.read_failed', {error: error.message}); renderHeader(); throw error;}
}
function highlightElement(root, query) {
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), nodes = [], needle = query.toLocaleLowerCase();
  while (walker.nextNode()) nodes.push(walker.currentNode);
  for (const textNode of nodes) {
    const text = textNode.textContent, lower = text.toLocaleLowerCase(), fragment = document.createDocumentFragment();
    let cursor = 0, index = lower.indexOf(needle);
    if (index < 0) continue;
    for (; index >= 0; index = lower.indexOf(needle, cursor)) {
      fragment.append(document.createTextNode(text.slice(cursor, index)), make('mark', '', text.slice(index, index + query.length)));
      cursor = index + query.length;
    }
    fragment.append(document.createTextNode(text.slice(cursor))); textNode.replaceWith(fragment);
  }
}
function searchTranscript() {
  for (const mark of $('messages').querySelectorAll('mark')) {const parent = mark.parentNode; mark.replaceWith(document.createTextNode(mark.textContent)); parent.normalize();}
  const query = $('transcript-query').value.trim(); matches = []; matchIndex = -1;
  if (query) messages.forEach((m, i) => {if (rendered[i] && m.text.toLocaleLowerCase().includes(query.toLocaleLowerCase())) {matches.push(i); highlightElement(rendered[i], query);}});
  $('reader').classList.toggle('searching', Boolean(query));
  $('match-count').textContent = query && !matches.length ? '0' : '';
  jumpMatch(1);
}
function jumpMatch(direction) {
  if (!matches.length) return;
  matchIndex = (matchIndex + direction + matches.length) % matches.length;
  const el = rendered[matches[matchIndex]];
  if (el.toolGroup) {el.toolGroup.open = true; el.open = true;}
  $('messages').querySelectorAll('mark.current').forEach(mark => mark.classList.remove('current'));
  el.querySelector('mark')?.classList.add('current'); el.scrollIntoView({block: 'center'}); $('match-count').textContent = (matchIndex + 1) + '/' + matches.length;
}

// --- where you are: `#session=<id>` is an open conversation (also the terminal's `↗ web` link), no hash is the list ---

function openSession(s) {
  if (key(s) === selectedKey) return;
  history.pushState({fromList: true}, '', '#session=' + encodeURIComponent(s.id));
  select(s).catch(failed);
}
function showList() {
  readSequence++; selectedKey = ''; state.activeSession = null;
  $('app').dataset.view = 'list'; $('welcome').hidden = false; $('reader').hidden = true;
  renderList();
}
function route() {
  let id = (/(?:^#|&)session=([^&]+)/.exec(location.hash) || [])[1] || '';
  try {id = decodeURIComponent(id);} catch {}
  const target = id && state.sessions.find(s => s.id === id || key(s) === id);
  if (!target) showList();
  else if (key(target) !== selectedKey) select(target).catch(failed);
}
function backToList() {
  if (history.state?.fromList) history.back();
  else {history.replaceState(null, '', location.pathname); showList();}
}

const showMoreFilters = popover('more-filter-btn', 'more-filter-popover');
$('refresh').addEventListener('click', () => refresh().catch(failed));
$('collapse').addEventListener('click', () => toggleSidebar());
$('back').addEventListener('click', backToList);
document.querySelectorAll('[data-filter]').forEach(el => el.addEventListener('click', () => setFilter(el.dataset.filter)));
$('global-search').addEventListener('input', event => {state.filter.query = event.target.value; limit = 60; renderList();});
$('show-temp').addEventListener('change', event => {state.filter.showTemp = event.target.checked; refresh().catch(failed);});
$('copy-resume').addEventListener('click', () => copy(state.activeSession.resumeCommand).catch(failed));
$('copy-id').addEventListener('click', () => copy(state.activeSession.id).catch(failed));
$('jump-top').addEventListener('click', () => {$('transcript').scrollTop = 0;});
$('jump-bottom').addEventListener('click', () => {$('transcript').scrollTop = $('transcript').scrollHeight;});
$('prev-turn').addEventListener('click', () => jumpToTurn(activeTurnIdx - 1));
$('next-turn').addEventListener('click', () => jumpToTurn(activeTurnIdx + 1));
$('sticky-prompt-bar').addEventListener('click', () => jumpToTurn(activeTurnIdx));
$('transcript').addEventListener('scroll', updateTurn, {passive: true});
$('transcript-query').addEventListener('input', () => {clearTimeout(searchTimer); searchTimer = setTimeout(searchTranscript, 180);});
$('transcript-query').addEventListener('keydown', event => {if (event.key === 'Enter') {event.preventDefault(); jumpMatch(event.shiftKey ? -1 : 1);}});
$('prev-match').addEventListener('click', () => jumpMatch(-1));
$('next-match').addEventListener('click', () => jumpMatch(1));
document.addEventListener('keydown', event => {
  const pressed = event.key.toLowerCase();
  if (event.metaKey || event.ctrlKey) {
    if (pressed === 'b') {event.preventDefault(); toggleSidebar();}
    if (pressed === 'k') {event.preventDefault(); toggleSidebar(false); $('global-search').focus();}
    return;
  }
  if (event.altKey || event.isComposing || event.target.matches('input, textarea')) return;
  if (pressed === ',') showSettings($('settings-popover').hidden);
  if (pressed === '[') jumpToTurn(activeTurnIdx - 1);
  if (pressed === ']') jumpToTurn(activeTurnIdx + 1);
});
window.addEventListener('error', event => {state.lastError = event.message;});
window.addEventListener('unhandledrejection', event => {state.lastError = String(event.reason);});
window.addEventListener('popstate', route);
toggleSidebar(localStorage.getItem('hub.sidebarCollapsed') === 'true');

// The list (and the open transcript) poll every 5 s while the tab is visible, and once more when it comes back
const listIdle = () => !document.hidden && !renaming();
setInterval(() => {if (listIdle()) refresh().catch(failed);}, 5000);
document.addEventListener('visibilitychange', () => {if (listIdle()) refresh().catch(failed);});
refreshQuota();
setInterval(() => {if (!document.hidden) refreshQuota();}, 60000);
refresh().then(() => {
  // Beside a wide list, start where you left off; a phone starts at the list
  const last = !location.hash && !phone.matches && state.sessions.find(s => key(s) === localStorage.getItem('hub.selected'));
  if (last) history.replaceState(null, '', '#session=' + encodeURIComponent(last.id));
  route();
}).catch(failed);
