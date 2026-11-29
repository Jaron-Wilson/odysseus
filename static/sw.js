// static/sw.js — Odysseus PWA Service Worker
// Strategy:
//   - HTML (navigation): stale-while-revalidate. Instant open from cache,
//     background refresh so the next open has latest HTML.
//   - JS/CSS (/static/*.js|.css): network-first, cache fallback for offline.
//     (So code/style edits show up on a normal reload, no manual cache clear.)
//   - Other static assets (images/fonts/libs): cache-first with bg refresh.
//   - API / non-GET: never cached.
// Bump CACHE_NAME whenever the precache list or SW logic changes.
const CACHE_NAME = 'odysseus-v371';

// KaTeX resolves these from its own stylesheet, so caching the CSS without them
// gives offline math fallback glyphs instead of proper typesetting.
const KATEX_FONTS = [
  'AMS-Regular', 'Caligraphic-Bold', 'Caligraphic-Regular',
  'Fraktur-Bold', 'Fraktur-Regular',
  'Main-Bold', 'Main-BoldItalic', 'Main-Italic', 'Main-Regular',
  'Math-BoldItalic', 'Math-Italic',
  'SansSerif-Bold', 'SansSerif-Italic', 'SansSerif-Regular',
  'Script-Regular',
  'Size1-Regular', 'Size2-Regular', 'Size3-Regular', 'Size4-Regular',
  'Typewriter-Regular',
].map(name => `/static/lib/katex/fonts/KaTeX_${name}.woff2`);

// Core shell precached on install so repeat opens are instant without any
// network wait. Keep this list in sync with the <script type="module"> tags
// and <link rel="stylesheet"> in index.html.
const PRECACHE = [
  '/',
  '/static/style.css',
  '/static/css/studio.css',
  '/static/css/studio-overlays.css',
  '/static/css/studio-pages-a.css',
  '/static/css/studio-pages-b.css',
  '/static/css/workspace.css',
  '/static/css/voiceCall.css',
  '/static/css/settingsNav.css',
  '/static/css/codePanel.css',
  '/static/css/whatsNew.css',
  '/static/js/uiDesign.js',
  '/static/js/codePanel.js',
  '/static/js/workspace/shell.js',
  '/static/js/workspace/chatPane.js',
  '/static/js/workspace/home.js',
  '/static/app.js',
  '/static/js/sharedGet.js',
  '/static/js/storage.js',
  '/static/js/ui.js',
  '/static/js/markdown.js',
  '/static/js/dragSort.js',
  '/static/js/sessions.js',
  '/static/js/memory.js',
  '/static/js/skills.js',
  '/static/js/tourHints.js',
  '/static/js/fileHandler.js',
  '/static/js/voiceRecorder.js',
  '/static/js/models.js',
  '/static/js/rag.js',
  '/static/js/presets.js',
  '/static/js/search.js',
  '/static/js/spinner.js',
  '/static/js/tts-ai.js',
  '/static/js/voiceCall.js',
  '/static/js/sttEngines.js',
  '/static/js/callHandoff.js',
  '/static/js/callPresenceWorker.js',
  '/static/js/ttsEngines.js',
  '/static/js/settingsNav.js',
  '/static/js/toolPages.js',
  '/static/js/toolGroups.js',
  '/static/js/whatsNew.js',
  '/static/js/searchEverything.js',
  '/static/js/document.js',
  '/static/js/gallery.js',
  '/static/js/chatRenderer.js',
  '/static/js/codeRunner.js',
  '/static/js/chatStream.js',
  '/static/js/chat.js',
  '/static/js/cookbook.js',
  '/static/js/search-chat.js',
  '/static/js/compare/index.js',
  '/static/js/theme.js',
  '/static/js/censor.js',
  '/static/js/settings.js',
  '/static/js/admin.js',
  '/static/js/chatgptAddon.js',
  '/static/js/init.js',
  '/static/js/slashCommands.js',
  '/static/js/emailInbox.js',
  '/static/js/emailLibrary/utils.js',
  '/static/js/emailLibrary/signatureFold.js',
  '/static/js/emailLibrary/state.js',
  '/static/js/notes.js',
  '/static/js/tasks.js',
  '/static/js/calendar.js',
  '/static/js/calendar/utils.js',
  '/static/js/calendar/reminders.js',
  '/static/js/group.js',
  '/static/js/keyboard-shortcuts.js',
  '/static/js/sidebar-layout.js',
  '/static/js/section-management.js',
  '/static/lib/highlight.min.js',
  // Math turns up in ordinary answers and KaTeX is small, so precaching it and
  // its fonts keeps formulas typeset offline. Mermaid is deliberately NOT
  // precached: at 3.5 MB it would re-download on every CACHE_NAME bump, a poor
  // trade for a library most sessions never touch. The network-first JS rule
  // below still caches it the first time a diagram renders, which is also
  // when it starts mattering offline.
  '/static/lib/katex/katex.min.js',
  '/static/lib/katex/katex.min.css',
  ...KATEX_FONTS,
  // OpenDyslexic is small (two woff2 files, ~230 KB total) — precache it so
  // the dyslexia-friendly font option works offline from the first install,
  // same reasoning as the KaTeX fonts above.
  '/static/fonts/OpenDyslexic-Regular.woff2',
  '/static/fonts/OpenDyslexic-Bold.woff2',
  // Proper PWA icons (manifest.json + apple-touch-icon + push notifications).
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/icon-maskable-512.png',
];

self.addEventListener('install', (e) => {
  e.waitUntil(
    caches.open(CACHE_NAME).then(cache =>
      // addAll is atomic — if any item fails, none are cached. Use individual
      // puts so a single 404 can't block the whole install.
      Promise.all(
        PRECACHE.map(url =>
          fetch(url, { cache: 'reload' })
            .then(res => res.ok ? cache.put(url, res) : null)
            .catch(() => null)
        )
      )
    )
  );
  self.skipWaiting();
});

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE_NAME).map(k => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (e) => {
  const url = new URL(e.request.url);

  // Never touch API calls or non-GET, or the code editor proxied at /ide/
  // (code-server runs its own service worker there).
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/ide/') || e.request.method !== 'GET') return;

  // HTML navigation: stale-while-revalidate the app shell — but ONLY for the
  // SPA root. Other navigations (e.g. a deep-linked /static/*.html page) must
  // go to the network/static handlers below; otherwise every navigation was
  // served the app index, replacing the page the user actually asked for.
  if (e.request.mode === 'navigate' && url.pathname === '/') {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const cached = await cache.match('/');
        const network = fetch(e.request).then(res => {
          if (res && res.ok) cache.put('/', res.clone());
          return res;
        }).catch(() => cached);
        return cached || network;
      })
    );
    return;
  }

  // JS/CSS: network-first — always try the network so code/style edits show up
  // on a normal reload; fall back to cache only when offline.
  // A URL carrying ?v=<content hash> (stamped by the server into the page and
  // import map) never changes content, so it is served from cache first.
  if (url.pathname.startsWith('/static/') && /\.(js|css)$/.test(url.pathname) && /(^|&)v=[0-9a-f]+/.test(url.search.slice(1))) {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const hit = await cache.match(e.request);
        if (hit) return hit;
        const res = await fetch(e.request);
        if (res && res.ok) cache.put(e.request, res.clone());
        return res;
      })
    );
    return;
  }

  if (url.pathname.startsWith('/static/') && /\.(js|css)(\?|$)/.test(url.pathname + url.search)) {
    e.respondWith(
      fetch(e.request).then(res => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE_NAME).then(cache => cache.put(e.request, copy));
        }
        return res;
      }).catch(() => caches.match(e.request))
    );
    return;
  }

  // Other static assets (images, fonts, libs): cache-first with background refresh.
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(
      caches.open(CACHE_NAME).then(async cache => {
        const cached = await cache.match(e.request);
        const fetching = fetch(e.request).then(res => {
          if (res && res.ok) cache.put(e.request, res.clone());
          return res;
        }).catch(() => cached);
        return cached || fetching;
      })
    );
    return;
  }
});

// ── Web Push ────────────────────────────────────────────────────────────────
// The payload arrives encrypted to this browser's own key and is decrypted by
// the user agent before we see it, so `data` here is already plaintext JSON.
self.addEventListener('push', (e) => {
  let payload = {};
  try {
    payload = e.data ? e.data.json() : {};
  } catch (_) {
    payload = { title: 'Odysseus', body: e.data ? e.data.text() : '' };
  }
  const title = payload.title || 'Odysseus';
  const options = {
    body: payload.body || '',
    // Replacing by tag rather than stacking: three updates about one print
    // should leave one notification, not three.
    tag: payload.tag || 'odysseus',
    renotify: true,
    data: { url: payload.url || '/' },
    icon: '/static/icons/icon-192.png',
    badge: '/static/icons/icon-192.png',
  };
  // "Continue your call with ..." (callHandoff.js): stays up until answered
  // or the offer runs out, and buzzes like a call.
  if (options.tag === 'odysseus-call') {
    options.requireInteraction = true;
    options.vibrate = [300, 150, 300];
  }
  e.waitUntil(self.registration.showNotification(title, options));
});

// Tapping focuses an already-open tab rather than piling up new ones.
self.addEventListener('notificationclick', (e) => {
  e.notification.close();
  const target = (e.notification.data && e.notification.data.url) || '/';
  // A call offer goes to an open page as a message (no reload); a closed
  // one opens at the offer and shows "Continue call here".
  const offer = /[?&]call_offer=([A-Za-z0-9_-]+)/.exec(target);
  e.waitUntil(
    clients.matchAll({ type: 'window', includeUncontrolled: true }).then((wins) => {
      for (const w of wins) {
        if (offer && 'focus' in w) {
          w.postMessage({ type: 'odysseus-call-offer', id: offer[1] });
          return w.focus();
        }
        if ('focus' in w) {
          if ('navigate' in w && target !== '/') w.navigate(target).catch(() => {});
          return w.focus();
        }
      }
      return clients.openWindow ? clients.openWindow(target) : undefined;
    })
  );
});
