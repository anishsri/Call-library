// Call Library service worker: lets the app open without internet.
// - App shell and the event list: network first, cached copy when offline.
// - Calls saved offline (audio, transcript, slides) live in the "cl-media" cache.
const SHELL = "cl-shell-v1";
const SHELL_FILES = ["./", "index.html", "manifest.webmanifest", "icon-192.png", "icon-180.png", "data/events.json"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(SHELL).then(c => c.addAll(SHELL_FILES)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", e => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin || url.pathname.includes("/api/")) return;
  const path = url.pathname;
  // Saved calls: serve the saved copy if there is one (no range requests: the app plays saved audio from a blob)
  if (/\/(media|tx|slides)\//.test(path)) {
    if (req.headers.has("range")) return;
    e.respondWith(caches.match(req, {ignoreSearch: true}).then(r => r || fetch(req)));
    return;
  }
  // App shell and event list: try the network, fall back to the last copy
  e.respondWith(
    fetch(req).then(r => {
      if (r.ok) { const copy = r.clone(); caches.open(SHELL).then(c => c.put(req, copy)); }
      return r;
    }).catch(() => caches.match(req, {ignoreSearch: true}).then(r => r || caches.match("index.html")))
  );
});
