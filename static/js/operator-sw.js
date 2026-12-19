/* KhetSaathi operator service worker. Served from /operator/sw.js (see operations/portal_views.py),
   which prepends KS_VERSION, KS_SHELL and KS_PRECACHE. */
"use strict";

var STATIC_CACHE = "ks-operator-static-" + self.KS_VERSION;
var DATA_CACHE = "ks-operator-data";
var API_PREFIX = "/operator/api/";

self.addEventListener("install", function (event) {
    event.waitUntil((async function () {
        var cache = await caches.open(STATIC_CACHE);
        await cache.addAll(self.KS_PRECACHE);
        try {
            // The signed-in page itself, so the portal opens with no network.
            var page = await fetch(self.KS_SHELL, { credentials: "same-origin" });
            if (page.ok && !page.redirected) await caches.open(DATA_CACHE).then(function (c) { return c.put(self.KS_SHELL, page); });
        } catch (e) { /* offline install: the shell is cached on the first online visit */ }
        await self.skipWaiting();
    })());
});

self.addEventListener("activate", function (event) {
    event.waitUntil((async function () {
        var names = await caches.keys();
        await Promise.all(names.filter(function (n) {
            return n.indexOf("ks-operator-static-") === 0 && n !== STATIC_CACHE;
        }).map(function (n) { return caches.delete(n); }));
        await self.clients.claim();
    })());
});

// A different operator may sign in on a shared phone: the page asks to forget the last one's jobs on log out.
self.addEventListener("message", function (event) {
    if (event.data && event.data.type === "clear") event.waitUntil(caches.delete(DATA_CACHE));
});

async function networkFirst(request, key) {
    var cache = await caches.open(DATA_CACHE);
    try {
        var response = await fetch(request);
        if (response.ok && !response.redirected) cache.put(key || request, response.clone());
        return response;
    } catch (e) {
        var cached = await cache.match(key || request);
        if (!cached) throw e;
        // Mark it so the page can say "last saved" instead of passing it off as live.
        var headers = new Headers(cached.headers);
        headers.set("X-KS-Cache", "1");
        return new Response(await cached.blob(), { status: cached.status, headers: headers });
    }
}

async function staleWhileRevalidate(request) {
    var cache = await caches.open(STATIC_CACHE);
    var cached = await cache.match(request);
    var refresh = fetch(request).then(function (response) {
        if (response.ok) cache.put(request, response.clone());
        return response;
    }).catch(function () { return null; });
    return cached || (await refresh) || Response.error();
}

self.addEventListener("fetch", function (event) {
    var request = event.request;
    if (request.method !== "GET") return;
    var url = new URL(request.url);
    if (url.origin !== self.location.origin) return;

    if (url.pathname === self.KS_SHELL) {
        event.respondWith(networkFirst(request, self.KS_SHELL).catch(function () {
            return new Response("<p>Offline. Open KhetSaathi once with a connection first.</p>", { status: 503, headers: { "Content-Type": "text/html" } });
        }));
    } else if (url.pathname.indexOf(API_PREFIX) === 0) {
        if (url.pathname === API_PREFIX + "session/") return;
        event.respondWith(networkFirst(request).catch(function () {
            return new Response(JSON.stringify({ error: "offline" }), { status: 503, headers: { "Content-Type": "application/json" } });
        }));
    } else if (url.pathname.indexOf("/static/") === 0 || url.pathname === "/operator/manifest.webmanifest") {
        event.respondWith(staleWhileRevalidate(request));
    }
});
