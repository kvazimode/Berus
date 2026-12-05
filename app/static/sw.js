/* Берусь — Service Worker: app-shell, Web Push, кнопка «Берусь». */
'use strict';

const CACHE = 'berus-shell-v7';
const SHELL = [
  '/',
  '/index.html',
  '/styles.css',
  '/app.js',
  '/nav.js',
  '/manifest.json',
  '/vendor/alpine.min.js',
  '/icons/icon-192.png',
  '/icons/icon-512.png',
  '/icons/badge-96.png',
];
// ядро приложения — network-first: кэш только офлайн-фолбэк,
// чтобы index/app/nav/styles/manifest не приходили в разных версиях
const CORE = ['/', '/index.html', '/app.js', '/nav.js', '/styles.css', '/manifest.json'];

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

  if (event.request.mode === 'navigate') {
    event.respondWith(fetch(event.request).catch(() => caches.match('/')));
    return;
  }
  // ядро (app.js/nav.js/styles.css/manifest.json/index.html): сначала сеть,
  // кэш — только когда сети нет; успешный ответ обновляет кэш
  if (CORE.includes(url.pathname)) {
    event.respondWith(
      fetch(event.request).then(resp => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE).then(cache => cache.put(event.request, copy));
        }
        return resp;
      }).catch(() => caches.match(event.request))
    );
    return;
  }
  // прочая статика app-shell (иконки, вендор): stale-while-revalidate
  event.respondWith(
    caches.match(event.request).then(cached => {
      const fresh = fetch(event.request).then(resp => {
        if (resp && resp.ok) {
          const copy = resp.clone();
          caches.open(CACHE).then(cache => cache.put(event.request, copy));
        }
        return resp;
      }).catch(() => cached);
      return cached || fresh;
    })
  );
});

/* ------------------------------------------------------------------- push */
self.addEventListener('push', event => {
  let p = {};
  try { p = event.data.json(); }
  catch (_) { p = { title: 'Берусь!', body: event.data ? event.data.text() : '' }; }

  const options = {
    body: p.body || '',
    icon: '/icons/icon-192.png',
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
