'use strict';
// Loaded first: `$`, the interface language, and what the settings popover remembers in this browser.
const $ = id => document.getElementById(id);
const phone = window.matchMedia('(max-width: 768px)');
const touch = window.matchMedia('(max-width: 768px), (any-pointer: coarse)');  // a tablet too: the wide page, read and loaded as on a phone

// `/i18n.js` sets MIXHUB_I18N. The language is the settings choice, else the `language` preference, else the
// browser language, else English. A key a language lacks falls back to English.
const I18N = window.MIXHUB_I18N || {preference: 'auto', default: 'en', strings: {}};
const LS_LANGUAGE = 'mixhub_language';
const LANG = (() => {
  const known = code => (I18N.strings[code] ? code : '');
  const nav = window.navigator || {};
  const wanted = nav.languages || (nav.language ? [nav.language] : []);
  return known(localStorage.getItem(LS_LANGUAGE)) || known(I18N.preference)
    || wanted.map(l => known(String(l).slice(0, 2).toLowerCase())).find(Boolean) || I18N.default || 'en';
})();
function t(key, vars) {
  const text = (I18N.strings[LANG] || {})[key] ?? (I18N.strings[I18N.default] || {})[key] ?? key;
  return vars ? text.replace(/\{(\w+)\}/g, (m, k) => (k in vars ? String(vars[k]) : m)) : text;
}
// Static markup: data-i18n (text), data-i18n-title (title and aria-label), data-i18n-aria, data-i18n-ph (placeholder)
function applyI18n() {
  document.documentElement.lang = LANG;
  document.querySelectorAll('[data-i18n]').forEach(el => {el.textContent = t(el.dataset.i18n);});
  document.querySelectorAll('[data-i18n-title]').forEach(el => {
    el.title = t(el.dataset.i18nTitle); el.setAttribute('aria-label', el.title);
  });
  document.querySelectorAll('[data-i18n-aria]').forEach(el => el.setAttribute('aria-label', t(el.dataset.i18nAria)));
  document.querySelectorAll('[data-i18n-ph]').forEach(el => {el.placeholder = t(el.dataset.i18nPh);});
}

// One row of buttons with one pressed. `name` is the data attribute: theme, surface or language.
function markChoice(name, value) {
  document.querySelectorAll('[data-' + name + '-choice]').forEach(btn => {
    const on = btn.dataset[name + 'Choice'] === value;
    btn.classList.toggle('active', on);
    btn.setAttribute('aria-pressed', String(on));
  });
}
function onChoice(name, fn) {
  document.querySelectorAll('[data-' + name + '-choice]').forEach(btn => btn.addEventListener('click', () => fn(btn.dataset[name + 'Choice'])));
}
const systemDark = window.matchMedia('(prefers-color-scheme: dark)');
function applyTheme(choice) {
  const mode = ['light', 'dark'].includes(choice) ? choice : 'system';
  localStorage.setItem('mixhub_theme_mode', mode);
  document.documentElement.dataset.theme = mode === 'system' ? (systemDark.matches ? 'dark' : 'light') : mode;
  markChoice('theme', mode);
}
function applySurface(choice) {
  const surface = ['solid', 'deep'].includes(choice) ? choice : 'subtle';
  localStorage.setItem('mixhub_surface_mode', surface);
  document.documentElement.dataset.surface = surface;
  markChoice('surface', surface);
}
function chooseLanguage(code) {
  if (code === 'auto') localStorage.removeItem(LS_LANGUAGE);
  else localStorage.setItem(LS_LANGUAGE, code);
  location.reload();
}

// The name shown for this machine: the one typed in settings, else what the server reports.
const LS_HOST = 'mixhub_host_label';
const cleanHostName = raw => String(raw || '').trim()
  .replace(/^MacBook-Pro\s*[·•-]\s*/i, '').replace(/-\d+(\.local)?$/i, '').replace(/\.local$/i, '');
function showHost(reported) {
  const host = cleanHostName(localStorage.getItem(LS_HOST)) || cleanHostName(reported) || 'Local';
  $('host-label').textContent = host;
  if (document.activeElement !== $('host-input')) $('host-input').value = host;
}

// Quota and machine lines fold together; on a phone they start folded so the list gets the screen.
const LS_USAGE = 'mixhub_quota_collapsed';
function foldUsage(folded) {
  $('usage').hidden = folded;
  $('usage-toggle').textContent = t(folded ? 'web.usage.show' : 'web.usage.hide');
  $('usage-toggle').setAttribute('aria-expanded', String(!folded));
}
function toggleUsage() {
  const folded = !$('usage').hidden;
  localStorage.setItem(LS_USAGE, folded ? '1' : '0');
  foldUsage(folded);
}

// A button that opens a popover; clicking elsewhere or Escape closes it.
function popover(buttonId, popId) {
  const pop = $(popId), btn = $(buttonId);
  const show = open => {pop.hidden = !open; btn.setAttribute('aria-expanded', String(open));};
  btn.addEventListener('click', () => show(pop.hidden));
  document.addEventListener('click', event => {if (!pop.contains(event.target) && !btn.contains(event.target)) show(false);});
  document.addEventListener('keydown', event => {if (event.key === 'Escape') show(false);});
  return show;
}

applyI18n();
applyTheme(localStorage.getItem('mixhub_theme_mode'));
applySurface(localStorage.getItem('mixhub_surface_mode'));
markChoice('language', localStorage.getItem(LS_LANGUAGE) || 'auto');
foldUsage(phone.matches ? localStorage.getItem(LS_USAGE) !== '0' : localStorage.getItem(LS_USAGE) === '1');
systemDark.addEventListener('change', () => applyTheme(localStorage.getItem('mixhub_theme_mode')));
onChoice('theme', applyTheme);
onChoice('surface', applySurface);
onChoice('language', chooseLanguage);
const showSettings = popover('settings-btn', 'settings-popover');
$('usage-toggle').addEventListener('click', toggleUsage);
$('host-save').addEventListener('click', () => {
  localStorage.setItem(LS_HOST, cleanHostName($('host-input').value).slice(0, 28));
  showHost(); showSettings(false);
});
