// 1. Cache version bump kiya (v9 se v10) taaki purana cache delete ho jaye
const CACHE = 'kiosk-v15';

// 2. Naye @vladmandic/human ke models add kiye (Face-API ke models hata diye)
const FACE_MODELS = [
  '/static/vendor/human/human.js',
  '/static/vendor/human/models/blazeface.json',
  '/static/vendor/human/models/blazeface.bin',
  '/static/vendor/human/models/faceres.json',
  '/static/vendor/human/models/faceres.bin',
  '/static/vendor/human/models/facemesh.json',
  '/static/vendor/human/models/facemesh.bin',
  '/static/vendor/human/models/antispoof.json',
  '/static/vendor/human/models/antispoof.bin',
  // Purane face-api models yahan se hata diye gaye hain
];

self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE).then(cache =>
      Promise.all(
        FACE_MODELS.map(url =>
          fetch(url)
            .then(res => { if (res.ok) return cache.put(url, res); })
            .catch(err => console.warn('Precache miss:', url, err))
        )
      )
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys()
      .then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);

  // Skip non-GET, API calls, and cross-origin (CDN) requests
  if (e.request.method !== 'GET') return;
  if (url.pathname.startsWith('/api/')) return;
  if (url.origin !== self.location.origin) return;

  const isStatic = url.pathname.startsWith('/static/');

  if (isStatic) {
    // Cache-first for static assets (includes Human models)
    e.respondWith(
      caches.match(e.request).then(hit => {
        if (hit) return hit;
        return fetch(e.request).then(res => {
          if (res.ok) {
            const clone = res.clone();
            caches.open(CACHE).then(c => c.put(e.request, clone));
          }
          return res;
        });
      })
    );
    return;
  }

  // Network-first for HTML, cache fallback if offline
  e.respondWith(
    fetch(e.request)
      .then(res => {
        if (res.ok) {
          const clone = res.clone();
          caches.open(CACHE).then(c => c.put(e.request, clone));
        }
        return res;
      })
      .catch(() => caches.match(e.request))
      .then(res => res || fetch(e.request))
  );
});