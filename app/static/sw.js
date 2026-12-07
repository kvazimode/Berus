/* Берусь — Service Worker: app-shell, Web Push, кнопка «Берусь». */
'use strict';

const CACHE = 'berus-shell-v17';
const SHELL = [
  '/',
  '/index.html',
  '/styles.css',
  '/app.js',
  '/nav.js',
  '/manifest.json',
  '/vendor/alpine.min.js',
  '/icons/icon-splash-192-v3.png',
  '/icons/icon-splash-512-v3.png',
  '/icons/icon-maskable-192-v3.png',
  '/icons/icon-maskable-512-v3.png',
  '/icons/icon-maskable-192.png',
  '/icons/badge-96.png',
];
// ядро приложения — stale-while-revalidate: мгновенно из кэша + фоновое обновление.
// Безопасно: URL активов версионные (?v=BUILD) — старая версия по новому URL не отдастся.
// sw.js/manifest.json — no-cache: всегда сеть, в кэш не пишем
const NO_CACHE = ['/sw.js', '/manifest.json'];

self.addEventListener('install', event => {
  event.waitUntil(
    caches.open(CACHE).then(cache => cache.addAll(SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', event => {
  event.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', event => {
  const url = new URL(event.request.url);
  if (event.request.method !== 'GET' || url.origin !== self.location.origin) return;
  // API — только сеть (никакой офлайн-очереди записи)
  if (url.pathname.startsWith('/api/')) return;

  // навигация — тот же SWR, что и index.html: шелл мгновенно из кэша,
  // фоновое обновление кладётся под ключ '/' (query deep-link не кэшируем)
  if (event.request.mode === 'navigate') {
    event.respondWith(swr(event.request, '/'));
    return;
  }
  // sw.js/manifest.json — только сеть (no-cache); у manifest офлайн-фолбэк из precache
  if (NO_CACHE.includes(url.pathname)) {
    event.respondWith(fetch(event.request).catch(() => caches.match(event.request)));
    return;
  }
  // ядро (index/app/nav/styles) и прочая статика app-shell (иконки, вендор):
  // stale-while-revalidate, ключ кэша — версионный URL запроса
  event.respondWith(swr(event.request, event.request));
});

// мгновенно из кэша + фоновое обновление; офлайн — кэш
function swr(request, key) {
  return caches.match(key).then(cached => {
    const fresh = fetch(request).then(resp => {
      if (resp && resp.ok) {
        const copy = resp.clone();
        caches.open(CACHE).then(cache => cache.put(key, copy));
      }
      return resp;
    }).catch(() => cached);
    return cached || fresh;
  });
}

/* ------------------------------------------------------------------- push */
self.addEventListener('push', event => {
  let p = {};
  try { p = event.data.json(); }
  catch (_) { p = { title: 'Берусь!', body: event.data ? event.data.text() : '' }; }

  const options = {
    body: p.body || '',
    icon: '/icons/icon-maskable-192.png',
    badge: '/icons/badge-96.png',
    tag: p.tag || undefined,
    renotify: !!p.tag,
    data: { url: p.url || '/', item_id: p.item_id || null, take: !!p.take },
  };
  // Кнопка ровно одна — «Берусь», только для задач без исполнителя
  if (p.take) options.actions = [{ action: 'take', title: 'Берусь' }];
  event.waitUntil(self.registration.showNotification(p.title || 'Берусь!', options));
});

self.addEventListener('notificationclick', event => {
  const data = event.notification.data || {};
  event.notification.close();

  if (event.action === 'take' && data.item_id) {
    event.waitUntil((async () => {
      try {
        const resp = await fetch('/api/items/' + data.item_id + '/take', {
          method: 'POST',
          credentials: 'same-origin',
          headers: { 'Content-Type': 'application/json' },
        });
        if (resp.ok) {
          // назначено на нажавшего; обновляем открытые окна приложения
          const wins = await self.clients.matchAll({ type: 'window' });
          wins.forEach(c => c.postMessage({ type: 'sync' }));
          return;
        }
        // 401 (сессия протухла) или 409 (уже взяли) — просто открыть задачу
        await openUrl(data.url);
      } catch (_) {
        await openUrl(data.url);
      }
    })());
    return;
  }

  event.waitUntil(openUrl(data.url || '/'));
});

async function openUrl(url) {
  const wins = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
  for (const client of wins) {
    if ('focus' in client) {
      await client.focus();
      if ('navigate' in client) {
        try { await client.navigate(url); } catch (_) { /* уже открыто */ }
      }
      return;
    }
  }
  return self.clients.openWindow(url);
}
