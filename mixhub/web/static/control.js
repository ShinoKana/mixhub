'use strict';
// Writing to the open session: the message box, and the agent's own terminal screen with a row of keys. Shown only when
// the server allows it (`web_control`). Loaded before app.js, which calls `showControl` whenever the open session changes.
const SCREEN_KEYS = [['esc', 'Esc'], ['up', '↑'], ['down', '↓'], ['enter', '⏎'], ['1', '1'], ['2', '2'], ['3', '3'], ['4', '4'], ['5', '5'], ['left', '←'], ['right', '→'],
  ['tab', 'Tab'], ['shift-tab', '⇧Tab'], ['space', '␣'], ['backspace', '⌫'], ['clear', 'Ctrl-U']];
let canWrite = false, controlKey = '', screenOn = false, screenMenu = '', screenDrawn = null, choicesDrawn = '', screenBusy = '', sending = '', keysSent = Promise.resolve();

// --- the terminal screen: colored text as tmux captured it ---

const ANSI = ['#3b3a38', '#e5856e', '#9ccb8e', '#f2c879', '#8fb4d6', '#c9a0d8', '#8cc8c4', '#d8d3ca', '#858076', '#f0a28f', '#b4dda8', '#f7d99b', '#abcbe6', '#dcbbe8', '#a9dcd8', '#f4f0e8'];
function xterm(n) {
  if (n < 16) return ANSI[n];
  if (n > 231) {const v = 8 + (n - 232) * 10; return `rgb(${v},${v},${v})`;}
  const step = v => (v ? 55 + v * 40 : 0), i = n - 16;
  return `rgb(${step(Math.floor(i / 36))},${step(Math.floor(i / 6) % 6)},${step(i % 6)})`;
}
function applySGR(params, style) {
  const p = params.split(/[;:]/).map(Number);
  for (let i = 0; i < p.length; i++) {
    const n = p[i];
    if (n === 0) for (const k of Object.keys(style)) delete style[k];
    else if (n === 1) style.bold = true;
    else if (n === 2) style.dim = true;
    else if (n === 7) style.inverse = true;
    else if (n === 22) {delete style.bold; delete style.dim;}
    else if (n === 27) delete style.inverse;
    else if (n >= 30 && n <= 37) style.fg = ANSI[n - 30];
    else if (n >= 90 && n <= 97) style.fg = ANSI[n - 82];
    else if (n >= 40 && n <= 47) style.bg = ANSI[n - 40];
    else if (n >= 100 && n <= 107) style.bg = ANSI[n - 92];
    else if (n === 39) delete style.fg;
    else if (n === 49) delete style.bg;
    else if (n === 38 || n === 48) {
      const color = p[i + 1] === 5 ? xterm(p[i + 2]) : `rgb(${p[i + 2]},${p[i + 3]},${p[i + 4]})`;
      style[n === 38 ? 'fg' : 'bg'] = color; i += p[i + 1] === 5 ? 2 : 4;
    }
  }
}
// Lines wrap to the phone; a rule or box edge as wide as the computer's window is cut instead.
function screenLines(text) {
  const style = {};
  return text.replace(/\s+$/, '').split('\n').map(raw => {
    const line = make('div', /[─━═╌▔▁]{12}/.test(raw) ? 'rule' : '');
    raw.split(/\x1b\[([\d;:]*)m/).forEach((part, i) => {
      if (i % 2) return applySGR(part || '0', style);
      part = part.replace(/\x1b(?:\][^\x07\x1b]*(?:\x07|\x1b\\)|\[[\d;?]*[A-Za-z]|[()].|.)/g, '');
      if (!part) return;
      const span = make('span', (style.bold ? 'b ' : '') + (style.dim ? 'd' : ''), part);
      const [fg, bg] = style.inverse ? [style.bg || '#161514', style.fg || '#d8d3ca'] : [style.fg, style.bg];
      if (fg) span.style.color = fg;
      if (bg) span.style.background = bg;
      line.append(span);
    });
    if (!line.textContent.trim()) line.textContent = ' ';
    return line;
  });
}
async function refreshScreen() {
  if (!screenOn || !controlKey || screenBusy === controlKey) return;  // one at a time, but not behind another session's
  const at = screenBusy = controlKey;
  try {
    const data = await api(endpoint(state.activeSession) + '/screen');
    if (at !== controlKey || !screenOn) return;
    const text = data.live ? data.text : null;
    screenMenu = data.menu || '';
    drawChoices(data.choices || []);
    if (text === screenDrawn) return;
    const el = $('screen'), first = screenDrawn === null, atEnd = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
    screenDrawn = text;
    el.replaceChildren(...(data.live ? screenLines(text) : [make('div', 'transcript-empty', t('web.screen.asleep'))]));
    if (first || atEnd) el.scrollTop = el.scrollHeight;
  } finally {if (screenBusy === at) screenBusy = '';}
}
// A numbered menu as full-width buttons
function drawChoices(choices) {
  const drawn = JSON.stringify([screenMenu, choices]);
  if (drawn === choicesDrawn) return;
  choicesDrawn = drawn;
  $('choices').hidden = !choices.length;
  $('choices').replaceChildren(...choices.map(c => {
    const el = button('', () => pressKey(c.key)); el.append(make('b', '', c.key), make('span', '', c.label)); return el;
  }));
}
function showScreen(on) {
  screenOn = on; screenDrawn = null; screenMenu = '';
  $('reader').classList.toggle('terminal', on);
  $('screen').hidden = $('screen-keys').hidden = !on;
  $('screen').replaceChildren(); drawChoices([]);
  $('screen-toggle').setAttribute('aria-pressed', String(on));
  if (on) refreshScreen().catch(failed);
}
// One after another: on a slow line Enter could overtake the arrow before it. After one that failed the rest are dropped.
function pressKey(name) {
  const at = controlKey, url = endpoint(state.activeSession) + '/key', body = {key: name, menu: screenMenu};
  const sent = keysSent.then(ok => (ok === false || at !== controlKey ? null : api(url, body)));
  const settled = keysSent = sent.then(() => true, () => false);
  settled.then(() => {if (keysSent === settled) keysSent = Promise.resolve();});
  return sent.finally(() => setTimeout(() => refreshScreen().catch(failed), 250));
}

// --- the message box ---

const draftKey = at => 'hub.draft.' + at;
function growBox() {
  const box = $('message-box');
  box.style.height = 'auto'; box.style.height = Math.min(box.scrollHeight + 2, 160) + 'px';
  $('message-send').disabled = Boolean(sending) || !box.value.trim();
}
// `session` is the open one, or null. Called again on every list refresh: only a change of session resets anything.
function showControl(session) {
  $('composer').hidden = !canWrite || !session; $('reader').classList.toggle('writable', canWrite);
  const at = canWrite && session ? key(session) : '';
  if (at) $('screen-toggle').classList.toggle('waiting', session.state === 'wait_input');
  if (at === controlKey) return;
  controlKey = at;
  $('message-box').value = at ? localStorage.getItem(draftKey(at)) || '' : '';
  growBox();
  showScreen(Boolean(at) && session.state === 'wait_input');  // it asked something: the choices are on its screen
}
const newId = () => Array.from(crypto.getRandomValues(new Uint8Array(12)), b => b.toString(16).padStart(2, '0')).join('');
// The same text sent again after a lost answer keeps its id, also after a reload, so it isn't typed twice
const attemptKey = at => 'hub.attempt.' + at;
function attemptId(at, text) {
  let last = null;
  try {last = JSON.parse(localStorage.getItem(attemptKey(at)));} catch (_) {}
  if (last?.text === text) return last.id;
  const id = newId(); localStorage.setItem(attemptKey(at), JSON.stringify({text, id}));
  return id;
}
async function sendMessage() {
  const box = $('message-box'), text = box.value.trim(), session = state.activeSession, at = controlKey;
  if (!text || sending || !at) return;
  sending = at; $('message-status').textContent = t(session.isLive ? 'web.write.sending' : 'web.write.waking'); growBox();
  try {
    await api(endpoint(session) + '/send', {text, id: attemptId(at, text)});
    localStorage.removeItem(attemptKey(at));
    if (localStorage.getItem(draftKey(at))?.trim() === text) localStorage.removeItem(draftKey(at));
    if (at === controlKey) {
      if (box.value.trim() === text) box.value = '';
      if (!screenOn) {
        const bubble = make('article', 'message user pending'); bubble.append(make('div', 'message-body', text));
        $('messages').append(bubble); $('transcript').scrollTop = $('transcript').scrollHeight;
      }
    }
    for (const wait of [1200, 3000]) setTimeout(() => {refresh().catch(failed); refreshScreen().catch(failed);}, wait);
  } catch (error) {
    if (at === controlKey && ['menu', 'draft', 'no_box', 'not_entered'].includes(error.code)) showScreen(true);
    throw error;
  } finally {sending = ''; $('message-status').textContent = ''; growBox();}
}

// With a keyboard and an empty box, Esc and the arrows go to the terminal on screen, and while it asks something its
// numbers and Enter too.
const TYPED_KEYS = {Escape: 'esc', ArrowUp: 'up', ArrowDown: 'down'};
const typedKey = event => (!screenOn || $('message-box').value || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey ? ''
  : TYPED_KEYS[event.key] || (!screenMenu ? '' : event.key === 'Enter' ? 'enter' : /^[1-9]$/.test(event.key) ? event.key : ''));

// Return makes a new line where the keyboard is on the screen: a phone, also on its side, and a tablet without a real one
const screenKeyboard = () => phone.matches || (touch.matches && window.visualViewport && window.innerHeight - window.visualViewport.height > 150);

// Called once by app.js, whose `button` this needs.
function startControl() {
  $('screen-keys').append(...SCREEN_KEYS.map(([name, label]) => button(label, () => pressKey(name))));
  $('screen-toggle').addEventListener('click', () => showScreen(!screenOn));
  $('message-send').addEventListener('click', () => sendMessage().catch(failed));
  $('message-box').addEventListener('input', () => {
    const text = $('message-box').value;
    if (text.trim()) localStorage.setItem(draftKey(controlKey), text); else localStorage.removeItem(draftKey(controlKey));
    growBox();
  });
  $('message-box').addEventListener('keydown', event => {
    if (event.isComposing || event.keyCode === 229) return;  // 229: Safari's Enter that only picks a word
    const name = typedKey(event);
    if (name) {event.preventDefault(); pressKey(name).catch(failed); return;}
    if (event.key !== 'Enter' || event.shiftKey || screenKeyboard()) return;
    event.preventDefault(); sendMessage().catch(failed);
  });
  setInterval(() => {if (!document.hidden) refreshScreen().catch(() => {});}, 1500);
  // iOS lays the keyboard over the page: keep the page as tall as what is left, so the box stays above it
  if (window.visualViewport) {
    const fit = () => {
      document.documentElement.style.setProperty('--visible', window.visualViewport.height + 'px');
      if (phone.matches) window.scrollTo(0, 0);
    };
    window.visualViewport.addEventListener('resize', fit); fit();
  }
}
