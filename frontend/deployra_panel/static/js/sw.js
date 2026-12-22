// Powiadomienia push. Celowo nic nie zapamiętuje: strony panelu są zawsze świeże z serwera.
self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => {
  let data = {};
  try { data = event.data.json(); } catch (e) { /* pusta wiadomość: pokazujemy samą nazwę */ }
  event.waitUntil(self.registration.showNotification(data.title || "Deployra", {
    body: data.body || "", tag: data.tag || undefined, renotify: !!data.tag, icon: "/static/img/app-192.png", badge: "/static/img/app-192.png", data: {url: data.url || "/"},
  }));
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = new URL(event.notification.data.url, self.location.origin);
  if (url.origin !== self.location.origin) return;
  event.waitUntil(self.clients.matchAll({type: "window", includeUncontrolled: true}).then((open) => {
    const tab = open.find((c) => c.url.startsWith(self.location.origin));
    return tab ? tab.focus().then((c) => (c.navigate ? c.navigate(url.href) : c)) : self.clients.openWindow(url.href);
  }));
});
