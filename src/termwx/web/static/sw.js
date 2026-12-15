// termwx service worker: keeps the app shell available so the home-screen app opens
// instantly; data always comes from the network (it's live weather).
const CACHE = "termwx-__VERSION__";
const SHELL = ["/", "/static/app.css", "/static/app.js", "/static/icon.svg", "/manifest.webmanifest"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (e) => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  const isShell = url.pathname === "/" || url.pathname.startsWith("/static/") || url.pathname === "/manifest.webmanifest";
  if (!isShell) return; // pages, events, radar, api: straight to the network
  // network first, so a new version shows up right away; the cache covers a flaky connection
  e.respondWith(
    fetch(e.request)
      .then((r) => {
        const copy = r.clone();
        caches.open(CACHE).then((c) => c.put(url.pathname === "/" ? "/" : e.request, copy));
        return r;
      })
      .catch(() => caches.match(url.pathname === "/" ? "/" : e.request)),
  );
});

// ── push notifications (see web/push.py): warnings near you, even with the app closed ──
self.addEventListener("push", (e) => {
  let m = {};
  try { m = e.data ? e.data.json() : {}; } catch { m = { body: e.data ? e.data.text() : "" }; }
  const urgent = !!m.urgent;
  e.waitUntil(self.registration.showNotification(m.title || "termwx", {
    body: m.body || "",
    tag: m.tag || "termwx",
    renotify: true, // an upgrade of the same warning still buzzes
    requireInteraction: urgent, // tornado warnings stay until you dismiss them
    vibrate: urgent ? [500, 200, 500, 200, 500] : [200],
    icon: "/static/icon-192.png",
    badge: "/static/icon-192.png",
    data: { url: m.url || "/#alerts" },
  }));
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const url = new URL((e.notification.data && e.notification.data.url) || "/#alerts", self.location.origin).href;
  e.waitUntil(self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((wins) => {
    for (const w of wins) {
      if (new URL(w.url).origin === self.location.origin) {
        return w.focus().then((f) => (f && f.navigate ? f.navigate(url) : f));
      }
    }
    return self.clients.openWindow(url);
  }));
});

// The browser rotated the subscription: hand the new one to termwx so alerts keep coming.
self.addEventListener("pushsubscriptionchange", (e) => {
  e.waitUntil((async () => {
    const info = await (await fetch("/push/key", { cache: "no-store" })).json();
    if (!info.available) return;
    const sub = e.newSubscription || await self.registration.pushManager.subscribe({
      userVisibleOnly: true, applicationServerKey: b64uBytes(info.key),
    });
    await fetch("/api/push/subscribe", {
      method: "POST", headers: { "Content-Type": "application/json", "X-Termwx": "1" },
      body: JSON.stringify({ subscription: sub.toJSON(), quiet: true }),
    });
  })());
});

function b64uBytes(s) {
  const raw = atob((s + "=".repeat((4 - (s.length % 4)) % 4)).replace(/-/g, "+").replace(/_/g, "/"));
  return Uint8Array.from(raw, (c) => c.charCodeAt(0));
}
