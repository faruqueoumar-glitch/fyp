const CACHE_NAME = 'pharmaaudit-os-v7';
const OFFLINE_URL = '/offline/';
const SYNC_TAG = 'pharmaaudit-outbox-sync';
const PRECACHE_URLS = [
  OFFLINE_URL,
  '/manifest.json',
  '/static/tailwind.min.css',
  '/static/js/storage_adapter.js',
  '/static/js/offline_outbox.js',
  '/static/js/offline_vault.js',
  '/static/js/sync_status.js',
  '/static/js/dispense_pos.js',
];

function isDispenseNavigation(url) {
  return url.origin === self.location.origin && url.pathname === '/dispense/';
}

function isStaticAsset(url) {
  return url.origin === self.location.origin && url.pathname.startsWith('/static/');
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(PRECACHE_URLS))
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.filter((key) => key !== CACHE_NAME).map((key) => caches.delete(key))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', (event) => {
  const requestUrl = new URL(event.request.url);
  if (
    requestUrl.origin === self.location.origin &&
    (requestUrl.pathname === '/healthz/' ||
      requestUrl.pathname === '/api/sync/pull/' ||
      requestUrl.pathname === '/api/sync/push/')
  ) {
    event.respondWith(
      fetch(new Request(event.request, { cache: 'no-store' }))
    );
    return;
  }

  if (event.request.mode === 'navigate') {
    event.respondWith(
      fetch(event.request)
        .then((response) => {
          if (response.ok && isDispenseNavigation(requestUrl)) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put('/dispense/', copy));
          }
          return response;
        })
        .catch(async () => {
          const dispenseCache = isDispenseNavigation(requestUrl)
            ? await caches.match('/dispense/')
            : null;
          return dispenseCache || caches.match(OFFLINE_URL);
        })
    );
    return;
  }

  if (isStaticAsset(requestUrl)) {
    event.respondWith(
      caches.match(event.request).then((cached) =>
        cached ||
        fetch(event.request).then((response) => {
          if (response.ok) {
            const copy = response.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy));
          }
          return response;
        })
      )
    );
  }
});

self.addEventListener('sync', (event) => {
  if (event.tag !== SYNC_TAG) return;
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clients) =>
      Promise.all(
        clients.map((client) =>
          client.postMessage({ type: 'PHARMAAUDIT_OUTBOX_SYNC' })
        )
      )
    )
  );
});
