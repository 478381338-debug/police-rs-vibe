/* 青山卫士移动端 Service Worker：只缓存显式白名单外壳，不缓存 API、动态页面和切片。 */
const CACHE = "qs-mobile-shell-v3";
const LEGACY_PREFIX = "qs-mobile-shell-";
const SHELL = [
  "/m",
  "/static/mobile.css",
  "/static/mobile.js",
  "/mobile.webmanifest",
  "/static/icon-192.png",
  "/static/icon-512.png",
];
const SHELL_PATHS = new Set(SHELL.map((path) => new URL(path, self.location.origin).pathname));

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys.filter((k) => k.startsWith(LEGACY_PREFIX) && k !== CACHE)
          .map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  /* 只接管白名单外壳；API、版本化切片、受限页面一律走网络与 HTTP 缓存策略。 */
  if (!SHELL_PATHS.has(url.pathname)) return;

  event.respondWith(
    fetch(req)
      .then((res) => {
        const cacheControl = (res.headers.get("Cache-Control") || "").toLowerCase();
        const forbidden = cacheControl.includes("private") || cacheControl.includes("no-store");
        if (res && res.ok && !forbidden) {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy)).catch(() => {});
        }
        return res;
      })
      .catch(async () => {
        const hit = await caches.match(req);
        if (hit) return hit;
        if (req.mode === "navigate") {
          const shell = await caches.match("/m");
          if (shell) return shell;
        }
        return new Response("离线且无缓存", { status: 503, headers: { "Content-Type": "text/plain; charset=utf-8" } });
      })
  );
});