const CACHE_NAME = "travelexpense-static-v1";
const STATIC_ASSETS = [
  "/static/theme.css?v=4",
  "/static/theme.js?v=1",
  "/static/logo.png?v=1",
  "/static/favicon.png?v=1",
  "/static/apple-touch-icon.png?v=1"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Cache-first for versioned static assets
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req).then((resp) => {
        const copy = resp.clone();
        caches.open(CACHE_NAME).then((cache) => cache.put(req, copy));
        return resp;
      }))
    );
    return;
  }

  // Network-first for HTML pages (never serve stale private ledger data)
  if (req.headers.get("accept")?.includes("text/html")) {
    event.respondWith(
      fetch(req).catch(() => new Response("Offline — please reconnect to view TravelExpense.", {
        status: 503,
        headers: { "Content-Type": "text/plain; charset=utf-8" }
      }))
    );
  }
});
