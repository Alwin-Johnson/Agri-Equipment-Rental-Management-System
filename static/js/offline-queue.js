/* Offline action queue for the operator portal.
   Actions (start, complete, diesel, breakdown, location) are stored in IndexedDB, photos included,
   and replayed in order when the network is back. Each action has a client UUID. */
(function (root) {
    "use strict";
    var DB_NAME = "ks-operator", STORE = "actions";
    var dbPromise = null;

    function uuid() {
        if (root.crypto && root.crypto.randomUUID) return root.crypto.randomUUID();
        return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, function (c) {
            var r = Math.random() * 16 | 0;
            return (c === "x" ? r : (r & 3 | 8)).toString(16);
        });
    }

    function open() {
        if (!dbPromise) dbPromise = new Promise(function (resolve, reject) {
            var req = root.indexedDB.open(DB_NAME, 1);
            req.onupgradeneeded = function () { req.result.createObjectStore(STORE, { keyPath: "seq", autoIncrement: true }); };
            req.onsuccess = function () { resolve(req.result); };
            req.onerror = function () { reject(req.error); };
        });
        return dbPromise;
    }

    function tx(mode, work) {
        return open().then(function (db) {
            return new Promise(function (resolve, reject) {
                var t = db.transaction(STORE, mode), store = t.objectStore(STORE), out = work(store);
                t.oncomplete = function () { resolve(out && out.result !== undefined ? out.result : undefined); };
                t.onerror = t.onabort = function () { reject(t.error); };
            });
        });
    }

    function list() {
        return tx("readonly", function (store) { return store.getAll(); }).then(function (rows) {
            return (rows || []).sort(function (a, b) { return a.seq - b.seq; });
        });
    }

    /* action: { type, assignmentId?, jobId?, payload: {}, files: { name: Blob }, bestEffort? } */
    function add(action) {
        var row = {
            uuid: uuid(), type: action.type, assignmentId: action.assignmentId || null, jobId: action.jobId || null,
            payload: action.payload || {}, files: action.files || {}, bestEffort: !!action.bestEffort,
            createdAt: new Date().toISOString(), status: "pending", error: "", attempts: 0,
        };
        return tx("readwrite", function (store) { return store.add(row); }).then(function (seq) { row.seq = seq; return row; });
    }

    function remove(seq) { return tx("readwrite", function (store) { return store.delete(seq); }); }

    function patch(seq, changes) {
        return tx("readwrite", function (store) {
            var get = store.get(seq);
            get.onsuccess = function () { if (get.result) store.put(Object.assign(get.result, changes)); };
            return get;
        });
    }

    var running = null;

    /* Replay pending actions in order. send(action) must return a fetch Response.
       2xx: drop. Network error, 5xx: stop and keep. 401/403: stop and report that sign-in is needed.
       Other 4xx: drop if bestEffort, otherwise mark failed (it stays visible and never blocks the rest).
       Returns { sent, failed, stopped: "network" | "auth" | "server" | null }. */
    function sync(send, hooks) {
        if (running) return running;
        hooks = hooks || {};
        running = (async function () {
            var result = { sent: 0, failed: 0, stopped: null };
            var rows = (await list()).filter(function (r) { return r.status === "pending"; });
            for (var i = 0; i < rows.length; i++) {
                var row = rows[i], response;
                try {
                    response = await send(row);
                } catch (e) {
                    if (e && e.ksRetryLater) { result.stopped = "server"; break; }
                    if (e && e.ksFailed) { await patch(row.seq, { status: "failed", error: e.message, attempts: row.attempts + 1 }); result.failed++; continue; }
                    result.stopped = "network"; break;
                }
                if (response.ok) {
                    var body = null;
                    try { body = await response.json(); } catch (e) { /* no body */ }
                    await remove(row.seq);
                    result.sent++;
                    if (hooks.onApplied) hooks.onApplied(row, body);
                } else if (response.status === 401 || response.status === 403) {
                    result.stopped = "auth"; break;
                } else if (response.status >= 500) {
                    result.stopped = "server"; break;
                } else if (row.bestEffort) {
                    await remove(row.seq);
                } else {
                    var message = "Rejected (" + response.status + ")";
                    try { message = (await response.json()).error || message; } catch (e) { /* keep default */ }
                    await patch(row.seq, { status: "failed", error: message, attempts: row.attempts + 1 });
                    result.failed++;
                }
            }
            return result;
        })().finally(function () { running = null; });
        return running;
    }

    root.KSQueue = { add: add, list: list, remove: remove, patch: patch, sync: sync, uuid: uuid };
})(self);
