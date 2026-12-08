
"use strict";

/* =====================================================
   R.A.A REELS — NEXUS SERVICE WORKER V5
   A1 EXPRESS
   ===================================================== */

const CONFIG = Object.freeze({
  VERSION: "v5",
  PREFIX: "raa-nexus-",

  NETWORK_TIMEOUT: 4000,
  MAX_STATIC_ENTRIES: 80,
  MAX_PAGE_ENTRIES: 20,

  CORE_FILES: [
    "/",
    "/index.html",
    "/manifest.json",
    "/logo.png"
  ],

  OFFLINE_MESSAGE:
    "R.A.A Reels is offline. Please reconnect and try again."
});

const CACHE = Object.freeze({
  CORE: `${CONFIG.PREFIX}core-${CONFIG.VERSION}`,
  STATIC: `${CONFIG.PREFIX}static-${CONFIG.VERSION}`,
  PAGES: `${CONFIG.PREFIX}pages-${CONFIG.VERSION}`
});

const PRIVATE_PATHS = [
  "/api",
  "/admin",
  "/health",
  "/share",
  "/robots.txt",
  "/sitemap.xml"
];

const STATIC_EXTENSIONS =
  /\.(?:css|js|mjs|png|jpg|jpeg|webp|svg|ico|woff|woff2|ttf)$/i;


/* =====================================================
   UTILITIES
   ===================================================== */

function isPrivatePath(pathname) {
  return PRIVATE_PATHS.some(path =>
    pathname === path || pathname.startsWith(path + "/")
  );
}

function isSameOrigin(url) {
  return url.origin === self.location.origin;
}

function isStaticRequest(request, url) {
  return (
    ["style", "script", "image", "font"].includes(request.destination) ||
    STATIC_EXTENSIONS.test(url.pathname)
  );
}

function isSafeResponse(response) {
  if (!response || !response.ok) return false;

  if (response.type !== "basic") return false;

  if (response.headers.has("Set-Cookie")) return false;

  const cacheControl =
    response.headers.get("Cache-Control") || "";

  if (/\b(no-store|private)\b/i.test(cacheControl)) {
    return false;
  }

  return true;
}

function normalizedPageRequest(request) {
  const url = new URL(request.url);

  // Only harmless app-shell parameters are allowed.
  if (url.search) {
    const allowed = ["source", "action"];

    for (const key of url.searchParams.keys()) {
      if (!allowed.includes(key)) return null;
    }

    if (url.searchParams.has("source") &&
        url.searchParams.get("source") !== "pwa") {
      return null;
    }

    if (url.searchParams.has("action") &&
        !["download", "history"].includes(
          url.searchParams.get("action")
        )) {
      return null;
    }
  }

  url.search = "";
  url.hash = "";

  return new Request(url.href, {
    method: "GET",
    credentials: "same-origin"
  });
}


/* =====================================================
   CACHE MANAGEMENT
   ===================================================== */

async function trimCache(cacheName, maxEntries) {
  const cache = await caches.open(cacheName);
  const keys = await cache.keys();

  if (keys.length <= maxEntries) return;

  const excess = keys.length - maxEntries;

  await Promise.all(
    keys.slice(0, excess).map(key => cache.delete(key))
  );
}

async function storeResponse(cacheName, request, response, limit) {
  try {
    if (!isSafeResponse(response)) return;

    const cache = await caches.open(cacheName);

    await cache.put(request, response.clone());

    await trimCache(cacheName, limit);

  } catch (error) {
    console.warn("[RAA] Cache storage failed:", error);
  }
}

async function removeOldCaches() {
  const names = await caches.keys();

  await Promise.all(
    names
      .filter(name =>
        name.startsWith(CONFIG.PREFIX) &&
        !Object.values(CACHE).includes(name)
      )
      .map(name => caches.delete(name))
  );
}


/* =====================================================
   NETWORK WITH TIMEOUT
   ===================================================== */

function timeoutPromise(milliseconds) {
  return new Promise((_, reject) => {
    setTimeout(
      () => reject(new Error("Network timeout")),
      milliseconds
    );
  });
}

async function fetchWithTimeout(request) {
  return Promise.race([
    fetch(request),
    timeoutPromise(CONFIG.NETWORK_TIMEOUT)
  ]);
}


/* =====================================================
   INSTALL — CORE APP CACHE
   ===================================================== */

self.addEventListener("install", event => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE.CORE);

      await Promise.allSettled(
        CONFIG.CORE_FILES.map(async file => {
          const response = await fetch(file, {
            cache: "reload"
          });

          if (!response.ok) {
            throw new Error(`Cannot cache ${file}`);
          }

          await cache.put(file, response);
        })
      );

      // Activate the latest version.
      await self.skipWaiting();

    })()
  );
});


/* =====================================================
   ACTIVATE — CLEANUP AND CLAIM
   ===================================================== */

self.addEventListener("activate", event => {
  event.waitUntil(
    (async () => {
      await removeOldCaches();

      await self.clients.claim();

      console.info("[RAA] NEXUS V5 activated.");

    })()
  );
});


/* =====================================================
   NAVIGATION — NETWORK FIRST
   ===================================================== */

async function handleNavigation(request) {
  const cacheKey = normalizedPageRequest(request);

  try {
    const response = await fetchWithTimeout(request);

    if (response.ok && cacheKey) {
      await storeResponse(
        CACHE.PAGES,
        cacheKey,
        response,
        CONFIG.MAX_PAGE_ENTRIES
      );
    }

    return response;

  } catch (error) {
    if (cacheKey) {
      const cached = await caches.match(cacheKey);

      if (cached) return cached;
    }

    const core = await caches.open(CACHE.CORE);

    const fallback =
      await core.match("/") ||
      await core.match("/index.html");

    if (fallback) return fallback;

    return new Response(CONFIG.OFFLINE_MESSAGE, {
      status: 503,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "no-store"
      }
    });
  }
}


/* =====================================================
   STATIC FILES — STALE WHILE REVALIDATE
   ===================================================== */

async function handleStatic(request) {
  const cache = await caches.open(CACHE.STATIC);
  const cached = await cache.match(request);

  const update = fetch(request)
    .then(async response => {
      await storeResponse(
        CACHE.STATIC,
        request,
        response,
        CONFIG.MAX_STATIC_ENTRIES
      );

      return response;
    });

  if (cached) {
    // Return cached content immediately.
    // Refresh cache in the background.
    return cached;
  }

  try {
    return await update;
  } catch {
    return new Response("Resource unavailable offline.", {
      status: 503,
      headers: {
        "Content-Type": "text/plain; charset=utf-8",
        "Cache-Control": "no-store"
      }
    });
  }
}


/* =====================================================
   FETCH — REQUEST ROUTER
   ===================================================== */

self.addEventListener("fetch", event => {
  const request = event.request;

  if (request.method !== "GET") return;

  const url = new URL(request.url);

  if (!isSameOrigin(url)) return;

  // Never intercept private or dynamic endpoints.
  if (isPrivatePath(url.pathname)) return;

  // Never cache range or authenticated requests.
  if (
    request.headers.has("Range") ||
    request.headers.has("Authorization")
  ) {
    return;
  }

  // Share links and other query-bearing requests
  // are never cached.
  if (
    url.search &&
    !(
      request.mode === "navigate" &&
      normalizedPageRequest(request)
    )
  ) {
    return;
  }

  if (request.mode === "navigate") {
    event.respondWith(handleNavigation(request));
    return;
  }

  if (isStaticRequest(request, url)) {
    event.respondWith(handleStatic(request));
  }
});


/* =====================================================
   MESSAGE — CONTROLLED CACHE OPERATIONS
   ===================================================== */

self.addEventListener("message", event => {
  const message = event.data;

  if (!message || typeof message.type !== "string") {
    return;
  }

  if (message.type === "SKIP_WAITING") {
    event.waitUntil(self.skipWaiting());
  }

  if (message.type === "CLEAR_APP_CACHE") {
    event.waitUntil(
      (async () => {
        const names = await caches.keys();

        await Promise.all(
          names
            .filter(name => name.startsWith(CONFIG.PREFIX))
            .map(name => caches.delete(name))
        );
      })()
    );
  }
});


/* =====================================================
   ERROR MONITORING
   ===================================================== */

self.addEventListener("error", event => {
  console.error("[RAA SW] Runtime error:", event.message);
});

self.addEventListener("unhandledrejection", event => {
  console.error("[RAA SW] Unhandled rejection:", event.reason);
});
