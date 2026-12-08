
"use strict";

/* =====================================================
   R.A.A REELS — NEXUS SERVICE WORKER V10.1
   A1 EXPRESS
   Lightweight • Secure • Offline App Shell
   ===================================================== */

const CONFIG = Object.freeze({
  VERSION: "v10.1",
  PREFIX: "raa-smart-hub-",

  NETWORK_TIMEOUT: 8000,
  MAX_STATIC_ENTRIES: 80,

  CORE_FILES: [
    "/",
    "/index.html",
    "/manifest.json",
    "/logo.png"
  ],

  PRIVATE_PATHS: [
    "/api",
    "/admin",
    "/health",
    "/share",
    "/robots.txt",
    "/sitemap.xml"
  ],

  OFFLINE_MESSAGE:
    "R.A.A Reels is offline. Connect to the internet to download media."
});

const CACHE = Object.freeze({
  CORE: `${CONFIG.PREFIX}core-${CONFIG.VERSION}`,
  STATIC: `${CONFIG.PREFIX}static-${CONFIG.VERSION}`
});


/* =====================================================
   UTILITIES
   ===================================================== */

function isSameOrigin(url) {
  return url.origin === self.location.origin;
}

function isPrivatePath(pathname) {
  return CONFIG.PRIVATE_PATHS.some(path =>
    pathname === path ||
    pathname.startsWith(path + "/")
  );
}

function isSafeResponse(response) {
  if (!response || !response.ok) return false;
  if (response.type !== "basic") return false;

  if (response.headers.has("Set-Cookie")) {
    return false;
  }

  const cacheControl =
    response.headers.get("Cache-Control") || "";

  if (/\b(no-store|private|no-cache)\b/i.test(cacheControl)) {
    return false;
  }

  const disposition =
    response.headers.get("Content-Disposition") || "";

  if (/attachment/i.test(disposition)) {
    return false;
  }

  return true;
}

function isSafeStaticRequest(request, url) {
  const allowedDestinations = [
    "style",
    "script",
    "image",
    "font"
  ];

  const allowedExtensions =
    /\.(?:css|js|mjs|png|jpg|jpeg|webp|svg|ico|woff|woff2|ttf)$/i;

  return (
    allowedDestinations.includes(request.destination) ||
    allowedExtensions.test(url.pathname)
  );
}

function isCacheableRequest(request, url) {
  if (request.method !== "GET") return false;
  if (!isSameOrigin(url)) return false;
  if (url.search || url.hash) return false;
  if (isPrivatePath(url.pathname)) return false;

  if (request.headers.has("Range")) return false;
  if (request.headers.has("Authorization")) return false;
  if (request.headers.has("Cookie")) return false;

  return true;
}


/* =====================================================
   CACHE MANAGEMENT
   ===================================================== */

async function trimCache(cacheName) {
  try {
    const cache = await caches.open(cacheName);
    const keys = await cache.keys();

    if (keys.length <= CONFIG.MAX_STATIC_ENTRIES) {
      return;
    }

    const excess =
      keys.length - CONFIG.MAX_STATIC_ENTRIES;

    await Promise.all(
      keys.slice(0, excess).map(key =>
        cache.delete(key)
      )
    );

  } catch (error) {
    console.warn("[RAA] Cache trim failed:", error);
  }
}

async function storeResponse(cacheName, request, response) {
  try {
    if (!isSafeResponse(response)) return;

    const url = new URL(request.url);

    if (!isCacheableRequest(request, url)) return;

    const cache = await caches.open(cacheName);

    await cache.put(request, response.clone());

    await trimCache(cacheName);

  } catch (error) {
    console.warn("[RAA] Cache storage failed:", error);
  }
}

async function removeOldCaches() {
  const names = await caches.keys();
  const currentCaches = Object.values(CACHE);

  await Promise.all(
    names
      .filter(name =>
        name.startsWith(CONFIG.PREFIX) &&
        !currentCaches.includes(name)
      )
      .map(name => caches.delete(name))
  );
}


/* =====================================================
   NETWORK TIMEOUT
   ===================================================== */

async function fetchWithTimeout(request) {
  const controller = new AbortController();

  const timeout = setTimeout(
    () => controller.abort(),
    CONFIG.NETWORK_TIMEOUT
  );

  try {
    return await fetch(request, {
      signal: controller.signal
    });

  } finally {
    clearTimeout(timeout);
  }
}


/* =====================================================
   OFFLINE RESPONSE
   ===================================================== */

function offlineResponse() {
  return new Response(
    `<!DOCTYPE html>
    <html lang="en">
    <head>
      <meta charset="UTF-8">
      <meta name="viewport" content="width=device-width, initial-scale=1">
      <meta name="theme-color" content="#09070e">
      <title>R.A.A Reels — Offline</title>
      <style>
        * { box-sizing: border-box; }

        body {
          margin: 0;
          min-height: 100vh;
          display: grid;
          place-items: center;
          background: #09070e;
          color: #fff;
          font-family: Arial, sans-serif;
          text-align: center;
          padding: 24px;
        }

        main { max-width: 380px; }

        h1 { color: #b58aff; }

        p {
          color: #bbb;
          line-height: 1.6;
        }

        button {
          padding: 13px 24px;
          border: 0;
          border-radius: 12px;
          background: #8b5cf6;
          color: white;
          font-weight: bold;
        }
      </style>
    </head>
    <body>
      <main>
        <h1>R.A.A REELS</h1>
        <h2>You are offline</h2>
        <p>${CONFIG.OFFLINE_MESSAGE}</p>
        <button onclick="location.reload()">Try Again</button>
        <p>A1 EXPRESS</p>
      </main>
    </body>
    </html>`,
    {
      status: 503,
      headers: {
        "Content-Type": "text/html; charset=utf-8",
        "Cache-Control": "no-store"
      }
    }
  );
}


/* =====================================================
   INSTALL — CORE APP SHELL
   ===================================================== */

self.addEventListener("install", event => {
  event.waitUntil(
    (async () => {
      const cache = await caches.open(CACHE.CORE);

      await Promise.allSettled(
        CONFIG.CORE_FILES.map(async file => {
          try {
            const response = await fetch(file, {
              cache: "reload",
              credentials: "same-origin"
            });

            if (isSafeResponse(response)) {
              await cache.put(file, response);
            }

          } catch (error) {
            console.warn(
              "[RAA] Core file unavailable:",
              file
            );
          }
        })
      );

      await self.skipWaiting();

      console.info("[RAA] NEXUS V10.1 installed.");
    })()
  );
});


/* =====================================================
   ACTIVATE — OLD CACHE CLEANUP
   ===================================================== */

self.addEventListener("activate", event => {
  event.waitUntil(
    (async () => {
      await removeOldCaches();

      await self.clients.claim();

      console.info("[RAA] NEXUS V10.1 activated.");
    })()
  );
});


/* =====================================================
   NAVIGATION — NETWORK FIRST
   ===================================================== */

async function handleNavigation(request) {
  try {
    const response = await fetchWithTimeout(request);

    if (response.ok) {
      const url = new URL(request.url);

      if (
        !url.search &&
        !url.hash &&
        !isPrivatePath(url.pathname)
      ) {
        await storeResponse(
          CACHE.CORE,
          new Request(url.origin + url.pathname),
          response
        );
      }
    }

    return response;

  } catch (error) {
    const cache = await caches.open(CACHE.CORE);

    const fallback =
      await cache.match("/") ||
      await cache.match("/index.html");

    if (fallback) return fallback;

    return offlineResponse();
  }
}


/* =====================================================
   STATIC FILES — STALE WHILE REVALIDATE
   ===================================================== */

async function handleStatic(request, event) {
  const cache = await caches.open(CACHE.STATIC);
  const cached = await cache.match(request);

  if (cached) {
    const refresh = fetchWithTimeout(request)
      .then(response =>
        storeResponse(CACHE.STATIC, request, response)
      )
      .catch(() => {
        console.warn("[RAA] Background refresh failed.");
      });

    event.waitUntil(refresh);

    return cached;
  }

  try {
    const response = await fetchWithTimeout(request);

    await storeResponse(
      CACHE.STATIC,
      request,
      response
    );

    return response;

  } catch (error) {
    return new Response(
      "Resource unavailable offline.",
      {
        status: 503,
        headers: {
          "Content-Type": "text/plain; charset=utf-8",
          "Cache-Control": "no-store"
        }
      }
    );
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
  if (isPrivatePath(url.pathname)) return;

  if (
    request.headers.has("Range") ||
    request.headers.has("Authorization") ||
    request.headers.has("Cookie")
  ) {
    return;
  }

  // Query-bearing requests must bypass the service worker.
  if (url.search || url.hash) return;

  if (request.mode === "navigate") {
    event.respondWith(
      handleNavigation(request)
    );
    return;
  }

  if (isSafeStaticRequest(request, url)) {
    event.respondWith(
      handleStatic(request, event)
    );
  }
});


/* =====================================================
   MESSAGE — CACHE CONTROL
   ===================================================== */

self.addEventListener("message", event => {
  const message = event.data;

  if (
    !message ||
    typeof message.type !== "string"
  ) {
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
            .filter(name =>
              name.startsWith(CONFIG.PREFIX)
            )
            .map(name => caches.delete(name))
        );

        console.info("[RAA] App caches cleared.");
      })()
    );
  }
});


/* =====================================================
   ERROR MONITORING
   ===================================================== */

self.addEventListener("error", event => {
  console.error(
    "[RAA SW] Runtime error:",
    event.message
  );
});

self.addEventListener("unhandledrejection", event => {
  console.error(
    "[RAA SW] Unhandled rejection:",
    event.reason
  );
});
