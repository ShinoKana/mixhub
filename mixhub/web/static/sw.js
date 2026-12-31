'use strict';
// The page's own files open from this device at once and are renewed in the background; session data is never kept here.
const FILES = ['/', '/style.css', '/i18n.js', '/settings.js', '/markdown.js', '/control.js', '/app.js', '/icon.png', '/manifest.webmanifest'];
self.addEventListener('install', event => {self.skipWaiting(); event.waitUntil(caches.open('page').then(c => c.addAll(FILES)));});
self.addEventListener('activate', event => event.waitUntil(self.clients.claim()));
self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== location.origin || !FILES.includes(url.pathname)) return;
  event.respondWith(caches.open('page').then(async cache => {
    const old = await cache.match(url.pathname);
    const fresh = fetch(event.request).then(r => {if (r.ok) return cache.put(url.pathname, r.clone()).then(() => r); return r;});
    if (!old) return fresh;
    event.waitUntil(fresh.catch(() => {}));
    return old;
  }));
});
