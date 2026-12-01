// Service worker: lets the app install on phones and PCs and open without the network.
// Network first (fresh code after every update), the cache only as an offline fallback;
// the API is never cached.
const CACHE = "aidd-ui-v2";
const SHELL = ["./", "index.html", "manifest.webmanifest", "icon.svg", "icon-192.png"];

self.addEventListener("install", (event) => {
  event.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (event) => {
  event.waitUntil(caches.keys()
    .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});

self.addEventListener("fetch", (event) => {
  const url = new URL(event.request.url);
  if (event.request.method !== "GET" || url.origin !== location.origin) return;
  if (!url.pathname.startsWith("/app/")) return; // /api, /download: network only
  event.respondWith(
    fetch(event.request, { cache: "no-cache" })
      .then(async (res) => {
        if (res.ok) { const copy = res.clone(); caches.open(CACHE).then((c) => c.put(event.request, copy)); return res; }
        // Cloudflare's error pages (1033 and others, HTTP 52x/530) while the tunnel reconnects:
        // the app's own copy opens instead, and it waits for the server by itself
        if (res.status >= 520) return (await caches.match(event.request, { ignoreSearch: true })) || (await caches.match("index.html")) || res;
        return res;
      })
      .catch(() => caches.match(event.request, { ignoreSearch: true }).then((r) => r || caches.match("index.html"))),
  );
});
