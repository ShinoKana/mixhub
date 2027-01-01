// The page's scripts in node, with a small fake DOM: enough to check what is rendered and requested, not how it looks.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {dirname, resolve} from 'node:path';
import test from 'node:test';
import {fileURLToPath} from 'node:url';
import vm from 'node:vm';

const root = resolve(dirname(fileURLToPath(import.meta.url)), '..');
const read = path => readFileSync(resolve(root, path), 'utf8');
const strings = Object.fromEntries(['en', 'zh', 'ja'].map(lang => [lang, JSON.parse(read(`mixhub/i18n/${lang}.json`))]));
const settle = async () => {for (let i = 0; i < 6; i++) await new Promise(r => setImmediate(r));};

class El {
  constructor(tag = 'div') {
    Object.assign(this, {tagName: tag.toUpperCase(), className: '', innerHTML: '', value: '', hidden: false, open: false, disabled: false,
      scrollTop: 0, scrollHeight: 0, clientHeight: 0, offsetTop: 0, dataset: {}, style: {}, children: [], attrs: {}, listeners: {}, text: ''});
    const classes = () => this.className.split(' ').filter(Boolean);
    this.classList = {
      contains: c => classes().includes(c),
      add: c => {if (!classes().includes(c)) this.className = [...classes(), c].join(' ');},
      remove: c => {this.className = classes().filter(x => x !== c).join(' ');},
      toggle: (c, on = !classes().includes(c)) => {this.classList[on ? 'add' : 'remove'](c); return on;},
    };
  }
  get textContent() {return this.text + this.children.map(c => c.textContent).join('');}
  set textContent(v) {this.text = String(v); this.children = [];}
  append(...nodes) {this.children.push(...nodes.flatMap(n => (n.tagName === 'FRAGMENT' ? n.children : [n])));}
  replaceChildren(...nodes) {this.text = ''; this.children = []; this.append(...nodes);}
  setAttribute(k, v) {this.attrs[k] = String(v);}
  addEventListener(type, fn) {(this.listeners[type] ||= []).push(fn);}
  async fire(type, init = {}) {
    const event = {type, target: this, key: '', preventDefault() {}, stopPropagation() {}, ...init};
    for (const fn of this.listeners[type] || []) await fn(event);
  }
  all() {return this.children.flatMap(c => [c, ...(c.all ? c.all() : [])]);}
  find(cls) {return this.all().find(c => c.classList?.contains(cls));}
  querySelector(sel) {return this.all().find(c => (sel.startsWith('.') ? c.classList?.contains(sel.slice(1)) : c.tagName === sel.toUpperCase())) || null;}
  querySelectorAll() {return [];}
  contains(el) {return el === this || this.all().includes(el);}
  matches() {return ['INPUT', 'TEXTAREA'].includes(this.tagName);}
  focus() {} select() {} remove() {} scrollIntoView() {}
}

const session = (id, extra = {}) => ({id, tool: 'claude', title: 'Title ' + id, cwd: '/work/app', updatedAt: 1700000000, isLive: true,
  pinned: false, section: 'active', state: 'seen', ...extra});

// `sessions()` and `messages()` are read on every request, so a test can change what the server says.
async function page({sessions = () => [], messages = () => [], detail = {}, conversation = {}, listing = {}, quota = [], language = 'en', languages, storage = {}, phone = false, touch = phone, hash = '', post, screen = {live: false}} = {}) {
  const els = {}, requests = [], copied = [], intervals = [], store = new Map(Object.entries(storage)), entries = [{state: null, hash}];
  const el = id => (els[id] ||= new El());
  const documentElement = new El('html'), docListeners = new El(), win = new El();
  const document = {documentElement, body: new El('body'), hidden: false, activeElement: null, getElementById: el, querySelectorAll: () => [],
    createElement: tag => new El(tag), createDocumentFragment: () => new El('fragment'), createTextNode: text => ({textContent: text}),
    createTreeWalker: () => ({nextNode: () => null}), addEventListener: (...a) => docListeners.addEventListener(...a)};
  const go = async n => {entries.length -= n; location.hash = entries.at(-1).hash; await win.fire('popstate');};
  const location = {hash, pathname: '/', reload() {}};
  const history = {
    get state() {return entries.at(-1).state;},
    pushState(state, _, url) {entries.push({state, hash: new URL(url, 'http://x/').hash}); location.hash = entries.at(-1).hash;},
    replaceState(state, _, url) {entries.pop(); history.pushState(state, _, url);},
    back: () => go(1),
  };
  const fetch = async (url, init) => {
    const write = init?.method === 'POST';
    requests.push(write ? `${init.method} ${url} ${init.body}` : url);
    const reply = write && post ? post(url)
      : write ? {ok: true}
      : url === '/api/quota' ? {items: quota}
      : url.split('?')[0].endsWith('/screen') ? screen
      : url.startsWith('/api/sessions/') ? {session: {...sessions().find(s => url.split('?')[0].endsWith(s.id)), ...detail}, messages: messages(), messageCount: messages().length, ...conversation}
      : {sessions: sessions(), counts: {live: 1}, warnings: [], host: 'box', machines: [], ...listing};
    return {ok: true, status: 200, json: async () => reply};
  };
  const context = {document, location, history, fetch, localStorage: {getItem: k => store.get(k) ?? null, setItem: (k, v) => store.set(k, String(v)), removeItem: k => store.delete(k)},
    MIXHUB_I18N: {preference: language, default: 'en', strings}, matchMedia: q => ({matches: q.includes('pointer') ? touch : q.includes('max-width') ? phone : true, addEventListener() {}}),
    navigator: {languages, clipboard: {writeText: async text => copied.push(text)}}, addEventListener: (...a) => win.addEventListener(...a),
    setTimeout: (fn, ms) => {if (!ms) fn(); return 1;}, clearTimeout() {}, setInterval: (fn, ms) => intervals.push({fn, ms}), NodeFilter: {SHOW_TEXT: 4}};
  context.crypto = crypto;
  context.window = context;
  vm.createContext(context);
  for (const name of ['settings.js', 'markdown.js', 'control.js', 'app.js']) vm.runInContext(read('mixhub/web/static/' + name), context, {filename: name});
  await settle();
  const cards = () => el('session-list').children.filter(c => c.classList.contains('session-card'));
  return {el, requests, copied, intervals, store, history, location, docListeners, documentElement, context, cards,
    run: code => vm.runInContext(code, context),
    tick: async () => {intervals.find(i => i.ms <= 5000).fn(); await settle();},
    open: async n => {await cards()[n].fire('click'); await settle();}};
}

test('sections and row states are the server\'s, and the page keeps no read marks of its own', async () => {
  const p = await page({sessions: () => [
    session('a', {section: 'pinned', pinned: true, state: 'working'}),
    session('b', {isLive: false, state: 'unread'}),  // asleep but still in the working set: Active, as in the terminal
    session('c', {state: 'wait_input'}), session('d', {isLive: true, section: 'recent'})]});
  const rows = p.el('session-list').children.map(c => (c.classList.contains('group-title') ? c.textContent : c.dataset.key + ' ' + c.dataset.state));
  assert.deepEqual(rows, ['Pinned1', 'claude:a working', 'Active2', 'claude:b unread', 'claude:c wait_input', 'Recent1', 'claude:d seen']);
  assert.deepEqual(p.cards().map(c => c.find('state-mark').attrs['aria-label']), ['Working', 'Unread', 'Waiting for you', undefined]);
  assert.equal(p.cards()[2].find('state-mark').textContent, 'Waiting');
  await p.open(1);
  assert.equal(p.cards()[1].dataset.state, 'seen', 'the open session is being read');
  assert.deepEqual([...p.store.keys()].filter(k => /read|seen/.test(k)), []);
});

test('pin and rename are the only writes; {ok: false} in a 200 reply is an error', async () => {
  const p = await page({sessions: () => [session('a')]});
  await p.cards()[0].find('card-actions').children[1].fire('click');
  await p.cards()[0].find('card-actions').children[0].fire('click');
  const input = p.cards()[0].find('card-title-input');
  input.value = 'New name'; await input.fire('keydown', {key: 'Enter'}); await settle();
  assert.deepEqual(p.requests.filter(r => r.startsWith('POST')), [
    'POST /api/sessions/claude/a/pin {"pinned":true}', 'POST /api/sessions/claude/a/rename {"title":"New name"}']);
  const bad = await page({sessions: () => [session('a')], post: () => ({ok: false, error: 'state file is broken'})});
  await bad.cards()[0].find('card-actions').children[1].fire('click');
  assert.equal(bad.el('toast').textContent, 'state file is broken');
  assert.ok(bad.el('toast').classList.contains('error'));
});

test('Enter that confirms an IME candidate does not save the name', async () => {
  const p = await page({sessions: () => [session('a')]});
  await p.cards()[0].find('card-actions').children[0].fire('click');
  const input = p.cards()[0].find('card-title-input');
  input.value = 'half'; await input.fire('keydown', {key: 'Enter', isComposing: true}); await settle();
  await input.fire('keydown', {key: 'Enter', keyCode: 229}); await settle();  // Safari's, after composing ended
  assert.deepEqual(p.requests.filter(r => r.startsWith('POST')), []);
});

test('the reply link and the resume command show only when the session has them', async () => {
  const url = 'https://claude.ai/code/session_01Ab';
  const p = await page({sessions: () => [session('a', {replyUrl: url}), session('b')], detail: {resumeCommand: 'cd /work/app && claude --resume a'}});
  await p.open(0);
  assert.deepEqual([p.el('reply-link').hidden, p.el('reply-link').href], [false, url]);
  await p.tick();
  assert.equal(p.el('copy-resume').hidden, false, 'still there after the list refreshes');
  await p.el('copy-resume').fire('click'); await p.el('copy-id').fire('click');
  assert.deepEqual(p.copied, ['cd /work/app && claude --resume a', 'a']);
  await p.open(1);
  assert.equal(p.el('reply-link').hidden, true);
  const moved = await page({sessions: () => [session('a')]});
  await moved.open(0);
  assert.equal(moved.el('copy-resume').hidden, true);
});

test('Back returns from a conversation to the list; the back button does the same after a deep link', async () => {
  const sessions = () => [session('a'), session('b')];
  const p = await page({sessions, phone: true, storage: {'hub.selected': 'claude:a'}});
  assert.equal(p.el('app').dataset.view, 'list', 'a phone starts at the list');
  await p.open(1);
  assert.deepEqual([p.el('app').dataset.view, p.location.hash], ['reader', '#session=b']);
  await p.history.back(); await settle();
  assert.deepEqual([p.el('app').dataset.view, p.location.hash, p.el('reader').hidden], ['list', '', true]);
  const linked = await page({sessions, phone: true, hash: '#session=b'});
  assert.equal(linked.el('app').dataset.view, 'reader');
  await linked.el('back').fire('click'); await settle();
  assert.deepEqual([linked.el('app').dataset.view, linked.location.hash], ['list', '']);
  const desk = await page({sessions, storage: {'hub.selected': 'claude:b'}});
  assert.equal(desk.location.hash, '#session=b', 'a wide window opens the last session again');
});

test('usage starts folded on a phone and open beside a list, and remembers a choice', async () => {
  assert.equal((await page({phone: true})).el('usage').hidden, true);
  const p = await page();
  assert.equal(p.el('usage').hidden, false);
  await p.el('usage-toggle').fire('click');
  assert.equal(p.el('usage').hidden, true);
  assert.equal((await page({storage: Object.fromEntries(p.store)})).el('usage').hidden, true);
});

test('Markdown tables: alignment, escaped pipes, uneven rows, and text that only looks like a table', async () => {
  const p = await page();
  const html = md => p.run(`markdown(${JSON.stringify(md)})`);
  assert.equal(html('before\n| Name | Size |\n|:--|--:|\n| `a\\|b` | **1** |\n| c |\nafter'),
    '<p>before</p><div class="table-scroll"><table><thead><tr><th>Name</th><th class="right">Size</th></tr></thead><tbody>'
    + '<tr><td><code>a|b</code></td><td class="right"><strong>1</strong></td></tr><tr><td>c</td><td class="right"></td></tr></tbody></table></div><p>after</p>');
  assert.match(html('a | b\n--- | :-:\n1 | 2'), /<th class="center">b<\/th>/);
  assert.match(html('| <img src=x> |\n|---|'), /&lt;img src=x&gt;/);
  assert.doesNotMatch(html('a | b\n---'), /<table/);
  assert.doesNotMatch(html('run a | b\nthen c'), /<table/);
  assert.doesNotMatch(html('```\n| a |\n|---|\n```'), /<table/);
});

test('runs of tool calls fold into one collapsed group and empty thinking is dropped', async () => {
  const p = await page({language: 'zh', sessions: () => [session('a')], messages: () => [
    {role: 'user', kind: 'message', text: 'check the repo'},
    {role: 'thinking', kind: 'thinking', text: ''},
    {role: 'tool', kind: 'tool_call', name: 'Bash', text: '{"command": "ls"}'},
    {role: 'tool', kind: 'tool_result', name: 'Bash', text: 'a.txt'},
    {role: 'thinking', kind: 'thinking', text: '   '},
    {role: 'tool', kind: 'tool_call', name: 'Bash', text: '{"command": "wc -l a.txt"}'},
    {role: 'tool', kind: 'tool_call', name: 'Read', text: '{"file_path": "a.txt"}'},
    {role: 'assistant', kind: 'message', text: 'one file'}]});
  await p.open(0);
  const shown = p.el('messages').children;
  assert.deepEqual(shown.map(c => c.className), ['message user', 'tool-group', 'message assistant', 'history-end']);
  const [summary, ...steps] = shown[1].children;
  assert.equal(shown[1].open, false);
  assert.equal(summary.textContent, '3 步Bash ×2 · Read');
  assert.deepEqual(steps.map(c => c.className), Array(4).fill('tool-details'));
});

test('one reply split by tool calls shows the agent name once, until the user speaks again', async () => {
  const say = (role, text) => ({role, kind: 'message', text});
  const p = await page({sessions: () => [session('a')], messages: () => [say('user', 'why'), say('assistant', 'Reading.'),
    {role: 'tool', kind: 'tool_call', name: 'Bash', text: 'x'}, say('assistant', 'Found it.'), say('user', 'thanks'), say('assistant', 'Welcome.')]});
  await p.open(0);
  const articles = p.el('messages').children.filter(c => c.tagName === 'ARTICLE');
  assert.deepEqual(articles.map(a => a.classList.contains('continued')), [false, false, true, false, false]);
});

test('quota shows used % like the terminal sidebar, and a dash where there is no data', async () => {
  const p = await page({quota: [{key: 'cc', rem_5h: 94, reset_5h: '19:10', rem_wk: 84, reset_wk: '11/04'}, {key: 'agy', rem_5h: null, rem_wk: 50, reset_wk: '11/01'}]});
  assert.deepEqual(p.el('quota').children.map(r => r.children.slice(1).map(c => c.textContent)),
    [['Claude', '5h6%19:10', 'wk16%11/04'], ['Codex', '5h–', 'wk–'], ['Gemini', '5h–', 'wk50%11/01']]);
});

test('machines: one line each, memory marked by pressure only, stale ones show no numbers', async () => {
  const p = await page({listing: {counts: {live: 5, liveProcesses: 6, liveMemoryMB: 2048}, machines: [
    {name: 'mini', local: false, status: 'ok', cpuPercent: null, memoryUsedMiB: 45 * 1024, memoryTotalMiB: 48 * 1024, pressure: 1},
    {name: 'Local', local: true, status: 'ok', cpuPercent: 32, memoryUsedMiB: 14.8 * 1024, memoryTotalMiB: 16 * 1024, pressure: 2},
    {name: 'old', local: false, status: 'stale', ageSec: 52, cpuPercent: 40, memoryUsedMiB: 1, memoryTotalMiB: 2, pressure: 4}]}});
  const rows = p.el('machines').children;
  assert.deepEqual(rows.map(r => r.children.map(c => c.textContent)), [['mini', '--%', '45.0/48G'], ['Local', '32%', '14.8/16G!'], ['old', '', 'stale 52s']]);
  assert.deepEqual(rows.map(r => r.children[2].className), ['m-mem p1', 'm-mem p2', 'm-mem px']);
  assert.equal(p.el('live-stats').textContent, '5 running', 'sessions, not processes');
  assert.match(p.el('live-stats').title, /2\.0 GB/);
});

test('interface language: settings choice, then preference, then browser language, then English', async () => {
  const lang = async options => {const p = await page(options); return [p.run("t('web.save')"), p.documentElement.lang];};
  assert.deepEqual(await lang({language: 'auto'}), ['Save', 'en']);
  assert.deepEqual(await lang({language: 'auto', languages: ['fr-FR', 'ja-JP']}), ['保存', 'ja']);
  assert.deepEqual(await lang({language: 'zh', languages: ['ja-JP']}), ['保存', 'zh']);
  assert.deepEqual(await lang({language: 'zh', storage: {mixhub_language: 'en'}}), ['Save', 'en']);
  const p = await page({language: 'ja'});
  assert.equal(p.run("t('web.list.more', {n: 3})"), '残り 3 件を表示');
  assert.equal(p.run("t('web.no_such_key')"), 'web.no_such_key');
});

test('the list refreshes every few seconds, and at once when the tab comes back', async () => {
  const p = await page(), lists = () => p.requests.filter(r => r.startsWith('/api/sessions?')).length;
  const before = lists();
  await p.tick();
  assert.equal(lists(), before + 1);
  await p.docListeners.fire('visibilitychange'); await settle();
  assert.equal(lists(), before + 2);
});

test('a conversation opens at its end and follows new replies, unless you scrolled up', async () => {
  let updatedAt = 1700000000;
  const p = await page({sessions: () => [session('a', {updatedAt})], messages: () => [{role: 'assistant', kind: 'message', text: 'm'}]});
  const scroller = p.el('transcript'), reads = () => p.requests.filter(r => r.startsWith('/api/sessions/claude/')).length;
  Object.assign(scroller, {scrollHeight: 3000, clientHeight: 600});
  await p.open(0);
  assert.deepEqual([reads(), scroller.scrollTop], [1, 3000]);
  updatedAt += 10; scroller.scrollHeight = 3400;
  scroller.scrollTop = 2800; await p.tick();
  assert.deepEqual([reads(), scroller.scrollTop], [2, 3400]);
  updatedAt += 10; scroller.scrollTop = 100; await p.tick();
  assert.deepEqual([reads(), scroller.scrollTop], [2, 100], 'no reload under your feet');
});

test('a long conversation offers the earlier part and keeps your place', async () => {
  const p = await page({sessions: () => [session('a')], messages: () => [{role: 'assistant', kind: 'message', text: 'm'}], conversation: {more: true, tail: 1000}});
  const scroller = p.el('transcript');
  Object.assign(scroller, {scrollHeight: 3000, clientHeight: 600});
  await p.open(0);
  assert.equal(p.requests.at(-1), '/api/sessions/claude/a?have=&tail=');
  assert.ok(!p.el('reader-meta').textContent.includes('msgs'), 'the count is of the part shown');
  scroller.scrollTop = 0;
  const earlier = p.el('messages').find('load-more');
  Object.defineProperty(p.el('messages'), 'replaceChildren', {value(...nodes) {this.children = [...nodes]; scroller.scrollHeight = 9000;}});
  await earlier.fire('click'); await settle();
  assert.equal(p.requests.filter(r => r.startsWith('/api/sessions/claude/a')).at(-1), '/api/sessions/claude/a?have=&tail=4000');
  assert.equal(scroller.scrollTop, 6000);
});

test('an unchanged list is not drawn again', async () => {
  let title = 'One';
  const p = await page({sessions: () => [session('a', {title})]});
  const row = () => p.el('session-list').children.at(-1), first = row();
  await p.tick(); assert.equal(row(), first);
  title = 'Two'; await p.tick(); assert.notEqual(row(), first);
});

test('the markup offers a filter per agent and only the message box writes to a session', () => {
  const html = read('mixhub/web/static/index.html');
  assert.deepEqual([...html.matchAll(/data-filter="(\w+)"/g)].map(m => m[1]), ['all', 'claude', 'codex', 'opencode', 'agy', 'live', 'deepseek']);
  for (const id of [...html.matchAll(/href="#([\w-]+)"/g)].map(m => m[1])) assert.ok(html.includes(`<symbol id="${id}"`), id);
  const ids = new Set([...html.matchAll(/ id="([\w-]+)"/g)].map(m => m[1]));
  for (const name of ['app.js', 'control.js', 'settings.js']) for (const [, id] of read('mixhub/web/static/' + name).matchAll(/\$\('([\w-]+)'\)/g)) assert.ok(ids.has(id), `${name}: #${id}`);
});

const writing = (extra = {}) => ({listing: {canWrite: true}, phone: true, ...extra});
const posts = p => p.requests.filter(r => r.startsWith('POST'));

test('no message box unless the server allows writing', async () => {
  const p = await page({sessions: () => [session('a')]});
  await p.open(0);
  assert.equal(p.el('composer').hidden, true);
  const q = await page(writing({sessions: () => [session('a')]}));
  assert.equal(q.el('composer').hidden, true, 'not on the list');
  await q.open(0);
  assert.equal(q.el('composer').hidden, false);
});

test('a message keeps its text and its id when it fails, and goes away when it is sent', async () => {
  let reply = {ok: false, code: 'working'};
  const p = await page(writing({sessions: () => [session('a')], post: () => reply}));
  await p.open(0);
  const box = p.el('message-box');
  box.value = 'look again'; await box.fire('input');
  assert.equal(p.store.get('hub.draft.claude:a'), 'look again');
  await box.fire('keydown', {key: 'Enter'}); await settle();
  assert.equal(posts(p).length, 0, 'Enter is a new line on a phone');
  await p.el('message-send').fire('click'); await settle();
  assert.equal(p.el('toast').textContent, strings.en['web.refused.working']);
  assert.equal(box.value, 'look again');
  reply = {ok: true};
  await p.el('message-send').fire('click'); await settle();
  assert.equal(posts(p).length, 2);
  assert.equal(posts(p)[0], posts(p)[1], 'a retry is the same request');
  assert.deepEqual([box.value, p.store.has('hub.draft.claude:a')], ['', false]);
});

test('unsent text belongs to its session', async () => {
  const p = await page(writing({sessions: () => [session('a'), session('b')]})), box = p.el('message-box');
  await p.open(0); box.value = 'for a'; await box.fire('input');
  await p.open(1); assert.equal(box.value, '');
  await p.open(0); assert.equal(box.value, 'for a');
});

test('a waiting session opens on its terminal, and a key names the menu on screen', async () => {
  const p = await page(writing({sessions: () => [session('a', {state: 'wait_input'}), session('b')],
    screen: {live: true, text: '\x1b[1mProceed?\x1b[0m\n\x1b[38;5;153m❯ 1. Yes\x1b[39m', menu: 'f1'}}));
  await p.open(0);
  const lines = p.el('screen').children;
  assert.deepEqual([p.el('screen').hidden, ...lines.map(l => l.textContent)], [false, 'Proceed?', '❯ 1. Yes']);
  assert.deepEqual([lines[0].children[0].className.trim(), lines[1].children[0].style.color], ['b', 'rgb(175,215,255)']);
  await p.el('screen-keys').children.find(b => b.textContent === '1').fire('click'); await settle();
  assert.deepEqual(posts(p), ['POST /api/sessions/claude/a/key {"key":"1","menu":"f1"}']);
  await p.open(1);
  assert.equal(p.el('screen').hidden, true);
});

test('a home-screen app comes back to the conversation it had open', async () => {
  const sessions = () => [session('a'), session('b')];
  const p = await page({sessions, phone: true, storage: {'hub.open': 'claude:b'}});
  assert.equal(p.location.hash, '#session=b');
  await p.el('back').fire('click'); await settle();
  assert.equal(p.store.has('hub.open'), false);
});

test('rows the server names by number come from the list and the conversation already here', async () => {
  let again = false;
  const say = text => ({role: 'assistant', kind: 'message', text});
  const p = await page({sessions: () => (again ? [1, session('a', {updatedAt: 1700000009})] : [session('a'), session('b')]), listing: {version: 'v1'},
    messages: () => (again ? [0, say('new')] : [say('old')]), conversation: {version: 't1', tail: 7}});
  await p.open(0);
  again = true; await p.tick();
  assert.deepEqual(p.cards().map(c => c.dataset.key), ['claude:b', 'claude:a']);
  assert.ok(p.requests.includes('/api/sessions?have=v1'));
  assert.equal(p.requests.at(-1), '/api/sessions/claude/a?have=t1&tail=7');
  assert.deepEqual(p.run('messages.map(m => m.text)').join(), 'old,new');
});

test('a phone draws the list it had before the first answer', async () => {
  const kept = JSON.stringify({sessions: [session('z')], canWrite: true});
  const p = await page({phone: true, storage: {'hub.list': kept, 'hub.open': 'claude:z'}, listing: {sessions: [], error: 'x'}});
  assert.equal(p.location.hash, '#session=z');
  assert.ok(p.requests.some(r => r.startsWith('/api/sessions/claude/z')));
});

test("a chat relay's notes become a line under the message on a phone", async () => {
  const p = await page({phone: true});
  const note = raw => JSON.parse(p.run(`JSON.stringify(relayNote(${JSON.stringify(raw)}))`));
  assert.deepEqual(note('[Chat·Home, answer with x --reply 1] [In reply to "ok [1]"] go on'), {text: 'go on', from: 'Chat·Home', quote: 'In reply to "ok [1]"'});
  assert.deepEqual(note('[Chat·Home, answer with x] go on'), {text: 'go on', from: 'Chat·Home', quote: ''});
  assert.deepEqual(note('[a whole message in brackets]'), {text: '[a whole message in brackets]'});
  assert.deepEqual(note('[x] short tags stay'), {text: '[x] short tags stay'});
});

test('a conversation opened before is there at once, then brought up to date', async () => {
  let answer = [{role: 'assistant', kind: 'message', text: 'first'}];
  const p = await page({sessions: () => [session('a'), session('b')], messages: () => answer, phone: true});
  await p.open(0); await p.el('back').fire('click'); await settle();
  assert.equal(p.run("talks.has('claude:a')"), true);
  answer = [{role: 'assistant', kind: 'message', text: 'second'}];
  await p.open(0);
  assert.equal(p.run('messages.map(m => m.text).join()'), 'second');
});

test('a keyboard answers the terminal on screen, and only while the box is empty', async () => {
  const p = await page({sessions: () => [session('a')], listing: {canWrite: true}, screen: {live: true, text: '1. Yes', menu: 'm1', choices: []}});
  await p.open(0);
  const sent = () => p.requests.filter(r => r.startsWith('POST')).map(r => r.replace(/^POST \S+\/(\w+) /, '$1 ')).map(r => {const [way, ...body] = r.split(' '); const b = JSON.parse(body.join(' ')); return way + ':' + (b.key || b.text);});
  const box = p.el('message-box'), press = async (key, more = {}) => {await box.fire('keydown', {key, ...more}); await settle();};
  await press('Escape'); assert.deepEqual(sent(), []);
  await p.el('screen-toggle').fire('click'); await settle();
  await press('2'); await press('ArrowDown'); await press('Enter'); await press('Enter', {keyCode: 229});
  assert.deepEqual(sent(), ['key:2', 'key:down', 'key:enter']);
  box.value = 'word'; await press('Enter', {keyCode: 229}); await press('ArrowUp');
  assert.equal(sent().length, 3);
  await press('Enter');
  assert.equal(sent().at(-1), 'send:word');
});

test('keys reach the terminal in the order they were pressed', async () => {
  const p = await page(writing({sessions: () => [session('a', {state: 'wait_input'})], screen: {live: true, text: '1. Yes', menu: 'm1', choices: []}}));
  await p.open(0);
  const real = p.context.fetch, waiting = [], done = [];
  p.context.fetch = async (url, init) => {
    if (init?.method !== 'POST') return real(url, init);
    await new Promise(r => waiting.push(r)); done.push(JSON.parse(init.body).key);
    return {ok: true, status: 200, json: async () => ({ok: true})};
  };
  const [down, enter] = ['↓', '⏎'].map(label => p.el('screen-keys').children.find(b => b.textContent === label));
  down.fire('click'); enter.fire('click'); await settle();
  assert.equal(waiting.length, 1, 'the second waits for the first');
  waiting[0](); await settle(); waiting[1](); await settle();
  assert.deepEqual(done, ['down', 'enter']);
});

test('a message whose answer was lost keeps its id across a reload', async () => {
  const sessions = () => [session('a')];
  const p = await page(writing({sessions, post: () => {throw new TypeError('offline');}}));
  await p.open(0);
  p.el('message-box').value = 'run it'; await p.el('message-box').fire('input');
  await p.el('message-send').fire('click'); await settle();
  const q = await page(writing({sessions, storage: Object.fromEntries(p.store)}));
  await q.open(0); assert.equal(q.el('message-box').value, 'run it');
  await q.el('message-send').fire('click'); await settle();
  assert.equal(posts(q)[0], posts(p)[0]);
  assert.deepEqual([...q.store.keys()].filter(k => /draft|attempt/.test(k)), []);
});

test('Return is a new line wherever the keyboard is on the screen', async () => {
  const p = await page(writing({phone: false, touch: true, sessions: () => [session('a')]}));
  await p.open(0);
  const box = p.el('message-box'); box.value = 'line one';
  p.context.innerHeight = 800; p.context.visualViewport = {height: 420};
  await box.fire('keydown', {key: 'Enter'}); await settle();
  assert.equal(posts(p).length, 0);
  p.context.visualViewport = {height: 800};
  await box.fire('keydown', {key: 'Enter'}); await settle();
  assert.equal(posts(p).length, 1, 'a real keyboard sends');
});

test('a reply that came while you were scrolled up is read once you are back at the end', async () => {
  let updatedAt = 1700000000, text = 'old';
  const p = await page({sessions: () => [session('a', {updatedAt})], messages: () => [{role: 'assistant', kind: 'message', text}]});
  await p.open(0);
  const scroller = p.el('transcript');
  Object.assign(scroller, {scrollHeight: 2000, clientHeight: 500, scrollTop: 0});
  updatedAt += 5; text = 'new'; await p.tick();
  assert.equal(p.run('messages[0].text'), 'old');
  scroller.scrollTop = 1500; await p.tick();
  assert.equal(p.run('messages[0].text'), 'new');
});

test('a stalled screen of one session does not keep the next one blank', async () => {
  const p = await page(writing({sessions: () => [session('a'), session('b')], screen: {live: true, text: 'hello', menu: '', choices: []}}));
  await p.open(0);
  const real = p.context.fetch;
  p.context.fetch = (url, init) => (url.includes('/a/screen') ? new Promise(() => {}) : real(url, init));
  await p.el('screen-toggle').fire('click'); await settle();
  await p.open(1); await p.el('screen-toggle').fire('click'); await settle();
  assert.equal(p.el('screen').textContent, 'hello');
});
