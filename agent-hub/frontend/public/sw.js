/* Sovereign Agent Hub — PWA Service Worker (Web Push + Deep-Link Routing) */

self.addEventListener('install', (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener('activate', (event) => {
  event.waitUntil(self.clients.claim());
});

function safeDecodeURIComponent(value) {
  try {
    return decodeURIComponent(value);
  } catch {
    return null;
  }
}

function resolveSafeTargetUrl(rawUrl) {
  if (typeof rawUrl !== 'string') {
    return '/?tab=inbox';
  }
  const trimmed = rawUrl.trim();
  if (
    !trimmed ||
    !trimmed.startsWith('/') ||
    trimmed.startsWith('//') ||
    trimmed.includes('\\')
  ) {
    return '/?tab=inbox';
  }

  let parsed;
  try {
    parsed = new URL(trimmed, self.location.origin);
  } catch {
    return '/?tab=inbox';
  }
  if (parsed.origin !== self.location.origin) {
    return '/?tab=inbox';
  }

  const pathname = parsed.pathname.replace(/\/+$/, '') || '/';
  if (
    pathname === '/vps' ||
    pathname.startsWith('/vps/') ||
    pathname === '/ops' ||
    pathname.startsWith('/ops/')
  ) {
    return '/?tab=vps';
  }
  if (pathname === '/crons' || pathname.startsWith('/crons/')) {
    return '/?tab=crons';
  }
  if (pathname === '/inbox' || pathname.startsWith('/inbox/')) {
    return '/?tab=inbox';
  }
  if (pathname === '/settings' || pathname.startsWith('/settings/')) {
    return '/?tab=settings';
  }
  const agentMatch = pathname.match(/^\/(?:agents|chat)\/([^/]+)(?:\/sessions\/([^/]+))?$/);
  if (agentMatch) {
    const decodedAgent = safeDecodeURIComponent(agentMatch[1]);
    if (!decodedAgent) {
      return '/?tab=inbox';
    }
    const params = new URLSearchParams({ tab: 'chats', agent: decodedAgent });
    if (agentMatch[2]) {
      const decodedSession = safeDecodeURIComponent(agentMatch[2]);
      if (!decodedSession) {
        return '/?tab=inbox';
      }
      params.set('session', decodedSession);
    }
    return `/?${params.toString()}`;
  }

  return `${parsed.pathname}${parsed.search}${parsed.hash}`;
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
