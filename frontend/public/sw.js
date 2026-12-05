/* ShareHouse Service Worker — Offline Read Cache + IndexedDB Mutation Outbox Sync */

const CACHE_NAME = 'sharehouse-shell-v1';
const OUTBOX_DB_NAME = 'sharehouse-outbox-v1';
const OUTBOX_STORE = 'mutations';
let latestCsrfToken = null;

const SAFE_READ_API_PREFIXES = [
  '/api/v1/house',
  '/api/v1/residents',
  '/api/v1/bills',
  '/api/v1/ledger/balances',
  '/api/v1/chores',
  '/api/v1/consumables',
  '/api/v1/calendar/events',
  '/api/v1/announcements',
  '/api/v1/house-rules',
  '/api/v1/kiosk/summary',
];

self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

function isSafeCacheableGet(url) {
  if (url.origin !== self.location.origin) return false;
  const path = url.pathname;
  if (path.includes('/api/v1/vault') || path.includes('/api/v1/banking/quarantine')) {
    return false;
  }
  if (path.includes('/api/v1/')) {
    return SAFE_READ_API_PREFIXES.some((prefix) => path.includes(prefix));
  }
  return path.endsWith('.js') || path.endsWith('.css') || path.endsWith('.svg') || path.endsWith('.png');
}

self.addEventListener('fetch', (event) => {
  const { request } = event;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (!isSafeCacheableGet(url)) return;

  event.respondWith(
    fetch(request, { credentials: 'include' })
      .then((networkRes) => {
        if (networkRes && networkRes.ok && networkRes.type === 'basic') {
          const clone = networkRes.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
        }
        return networkRes;
      })
      .catch(() => caches.match(request))
  );
});

function openOutboxDb() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(OUTBOX_DB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(OUTBOX_STORE)) {
        db.createObjectStore(OUTBOX_STORE, { keyPath: 'idempotencyKey' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

async function replayOutbox() {
  const db = await openOutboxDb();
  const items = await new Promise((resolve, reject) => {
    const tx = db.transaction(OUTBOX_STORE, 'readonly');
    const store = tx.objectStore(OUTBOX_STORE);
    const req = store.getAll();
    req.onsuccess = () => resolve(req.result || []);
    req.onerror = () => reject(req.error);
  });

  for (const item of items) {
    try {
      const headers = new Headers(item.headers || {});
      headers.set('Idempotency-Key', item.idempotencyKey);
      if (latestCsrfToken) {
        headers.set('X-CSRF-Token', latestCsrfToken);
      }
      if (!headers.has('Content-Type') && item.body) {
        headers.set('Content-Type', 'application/json');
      }
      const res = await fetch(item.url, {
        method: item.method,
        headers,
        body: item.body || undefined,
        credentials: 'include',
      });
      if (res.ok || (res.status >= 400 && res.status < 500 && res.status !== 408 && res.status !== 429)) {
        await new Promise((resolve, reject) => {
          const tx = db.transaction(OUTBOX_STORE, 'readwrite');
          tx.objectStore(OUTBOX_STORE).delete(item.idempotencyKey);
          tx.oncomplete = () => resolve();
          tx.onerror = () => reject(tx.error);
        });
      }
    } catch {
      // Network still unavailable; stop replay and wait for next sync
      break;
    }
  }
}

self.addEventListener('sync', (event) => {
  if (event.tag === 'sharehouse-outbox-sync') {
    event.waitUntil(replayOutbox());
  }
});

self.addEventListener('message', (event) => {
  if (!event.data) return;
  if (event.data.type === 'SET_CSRF_TOKEN') {
    latestCsrfToken = event.data.csrfToken || null;
  } else if (event.data.type === 'REPLAY_OUTBOX') {
    event.waitUntil(replayOutbox());
  }
});
