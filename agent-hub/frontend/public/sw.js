/* Sovereign Agent Hub — PWA Service Worker (Web Push + Deep-Link Routing) */

self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

function resolveSafeTargetUrl(rawUrl) {
  if (typeof rawUrl === 'string' && rawUrl.startsWith('/') && !rawUrl.startsWith('//')) {
    return rawUrl;
  }
  return '/?tab=inbox';
}

self.addEventListener('push', (event) => {
  let payload = {
    title: 'Sovereign Agent Hub',
    body: 'New fleet briefing received.',
    severity: 'info',
    url: '/?tab=inbox',
    tag: 'agent-hub-briefing',
  };

  if (event.data) {
    try {
      const parsed = event.data.json();
      if (parsed && typeof parsed === 'object') {
        payload = {
          title: typeof parsed.title === 'string' && parsed.title ? parsed.title : payload.title,
          body:
            typeof parsed.summary === 'string' && parsed.summary
              ? parsed.summary
              : typeof parsed.body === 'string' && parsed.body
                ? parsed.body
                : payload.body,
          severity: typeof parsed.severity === 'string' ? parsed.severity : payload.severity,
          url: resolveSafeTargetUrl(parsed.url || parsed.link_url),
          tag: typeof parsed.tag === 'string' && parsed.tag ? parsed.tag : payload.tag,
        };
      }
    } catch {
      const text = event.data.text();
      if (text) {
        payload.body = text;
      }
    }
  }

  const severityPrefix =
    payload.severity === 'critical'
      ? '[CRITICAL] '
      : payload.severity === 'warning'
        ? '[WARNING] '
        : '';

  event.waitUntil(
    self.registration.showNotification(`${severityPrefix}${payload.title}`, {
      body: payload.body,
      icon: '/icon.svg',
      badge: '/icon.svg',
      tag: payload.tag,
      renotify: payload.severity === 'critical',
      requireInteraction: payload.severity === 'critical',
      data: {
        url: payload.url || '/?tab=inbox',
        severity: payload.severity,
      },
    }),
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const targetUrl = resolveSafeTargetUrl(event.notification?.data?.url);

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
      const destination = new URL(targetUrl, self.location.origin).href;
      for (const client of windowClients) {
        if (client.url.startsWith(self.location.origin)) {
          if (typeof client.navigate === 'function') {
            return client.navigate(destination).then(() => client.focus());
          }
          return client.focus();
        }
      }
      return self.clients.openWindow(destination);
    }),
  );
});
