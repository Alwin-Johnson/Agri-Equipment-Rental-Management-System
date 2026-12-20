/* KhetSaathi operator portal. Talks to /operator/api/ and queues actions while offline (offline-queue.js). */
(function () {
    "use strict";

    var API = "/operator/api/";
    var MAX_FIX_ACCURACY_M = 25;   // boundary walk ignores fixes worse than this
    var MIN_STEP_M = 3;            // ...and fixes closer than this to the last point

    var TEXT = {
        en: {
            logout: "Log out", syncNow: "Sync now", tabToday: "Today", tabUpcoming: "Upcoming", tabActive: "Active", tabCompleted: "Completed",
            diesel: "Diesel fill", breakdown: "Report breakdown", offline: "Offline", waiting: "{n} actions waiting to sync",
            waiting1: "1 action waiting to sync", signIn: "Sign in again to sync", signInLink: "Sign in", lastSaved: "Showing the last saved list. It may be out of date.",
            noJobs: "No jobs here.", loading: "Loading…", start: "Start job", complete: "Complete job", shareLocation: "Share location", dieselShort: "Diesel",
            pending: "Pending sync", farmer: "Farmer", village: "Village", machine: "Machine", slot: "Slot", area: "Booked area", acres: "acres",
            st_SCHEDULED: "Scheduled", st_IN_PROGRESS: "In progress", st_COMPLETED: "Completed", st_QUEUED: "Queued", st_REQUESTED: "Requested", st_CANCELLED: "Cancelled",
            started: "Started", meter: "Meter", call: "Call", cancel: "Cancel", close: "Close",
            startTitle: "Start job", meterPhoto: "Hour-meter photo", meterReading: "Hour-meter reading", readingHint: "Photo is optional. Type the reading if the photo cannot be read.",
            ocrReading: "Detected {v}. Check it against the meter and fix it if it is wrong.", ocrFailed: "Could not read the photo. Type the reading.",
            ocrOffline: "No connection. Type the reading.", ocrBusy: "Reading the photo…", confirmStart: "Confirm and start",
            completeTitle: "Complete job", endReading: "Ending hour-meter reading", startedAt: "Started at {v}", endPhoto: "Ending meter photo",
            fieldPhoto: "Field photo", acresCovered: "Acres covered", confirmComplete: "Confirm and complete",
            walk: "Walk field boundary", walkStart: "Start walking", walkStop: "Stop", walkUndo: "Undo", walkReset: "Reset", walkAdd: "Add point here",
            walkPoints: "{n} points", walkAccuracy: "accuracy {m} m", walkNoFix: "waiting for GPS…", walkNeed: "Walk the edge and add at least 3 points.",
            walkArea: "about {a} acres", walkUnsupported: "This phone cannot give a GPS location.", walkHelp: "Walk once round the field edge. Points are added as you move.",
            useLocation: "Attach my location",
            dieselTitle: "Diesel fill", litres: "Litres", amount: "Amount (₹)", forJob: "For job (optional)", noJob: "No job", saveFill: "Save fill",
            breakdownTitle: "Report breakdown", fault: "What is wrong?", sendReport: "Send report", chooseMachine: "Choose machine",
            queued: "Saved. It will sync when you are online.", synced: "Synced {n}.", syncFailed: "{n} could not be saved. See Needs attention.",
            attention: "Needs attention", retry: "Retry", discard: "Discard", locationSaved: "Location saved.", locationFailed: "Could not get your location.",
            typeStart: "Start job", typeComplete: "Complete job", typeDiesel: "Diesel fill", typeBreakdown: "Breakdown", typeLocation: "Location",
            needReading: "Enter the hour-meter reading.", needAcres: "Enter the acres covered.", needLitres: "Enter litres and amount.", needMachine: "Choose a machine.", needFault: "Describe the fault.",
            lowerReading: "The ending reading is lower than the starting reading ({v}).", discardAll: "{n} actions have not synced and will be lost. Log out anyway?",
            install: "Install app", installTitle: "Install KhetSaathi", installIosSteps: "In Safari, tap the Share button (square with an arrow), then choose \"Add to Home Screen\".",
            installDone: "Installed. Open KhetSaathi from your home screen.",
            installWhy: "Install KhetSaathi on this phone to open it from the home screen and use it without internet.", notNow: "Not now",
            farmerConfirm: "Farmer confirms", typeFarmer_confirm: "Farmer confirmation", bill: "Bill", hours: "Hours worked",
            confirmTitle: "Farmer confirms", confirmHand: "Hand this screen to the farmer.", confirmYes: "Yes, this is correct — sign",
            confirmNo: "No, I disagree", confirmLater: "Skip — farmer will confirm later", billLater: "Shown after sync",
            signHere: "Farmer, sign here", clearSign: "Clear", submitSign: "Submit", back: "Back",
            signNeeded: "Ask the farmer to sign first.", reasonLabel: "Why does the farmer disagree?", reasonNeeded: "Write the reason.",
            sendDispute: "Send dispute", confirmedByFarmer: "Farmer confirmed ✓", disputedByFarmer: "Disputed", awaitingFarmer: "Awaiting farmer",
        },
        hi: {
            logout: "लॉग आउट", syncNow: "अभी सिंक करें", tabToday: "आज", tabUpcoming: "आने वाले", tabActive: "चालू", tabCompleted: "पूरे हुए",
            diesel: "डीज़ल भरा", breakdown: "खराबी बताएँ", offline: "ऑफ़लाइन", waiting: "{n} काम सिंक होने के इंतज़ार में",
            waiting1: "1 काम सिंक होने के इंतज़ार में", signIn: "सिंक के लिए दोबारा साइन इन करें", signInLink: "साइन इन", lastSaved: "आख़िरी सहेजी सूची दिख रही है। यह पुरानी हो सकती है।",
            noJobs: "यहाँ कोई काम नहीं।", loading: "लोड हो रहा है…", start: "काम शुरू करें", complete: "काम पूरा करें", shareLocation: "लोकेशन भेजें", dieselShort: "डीज़ल",
            pending: "सिंक बाकी", farmer: "किसान", village: "गाँव", machine: "मशीन", slot: "समय", area: "बुक किया रकबा", acres: "एकड़",
            st_SCHEDULED: "तय", st_IN_PROGRESS: "चालू", st_COMPLETED: "पूरा", st_QUEUED: "कतार में", st_REQUESTED: "अनुरोध", st_CANCELLED: "रद्द",
            started: "शुरू", meter: "मीटर", call: "फ़ोन करें", cancel: "रद्द करें", close: "बंद करें",
            startTitle: "काम शुरू करें", meterPhoto: "आवर-मीटर की फ़ोटो", meterReading: "आवर-मीटर रीडिंग", readingHint: "फ़ोटो ज़रूरी नहीं। फ़ोटो न पढ़ी जाए तो रीडिंग खुद लिखें।",
            ocrReading: "{v} पढ़ा गया। मीटर से मिलाएँ, गलत हो तो सुधारें।", ocrFailed: "फ़ोटो नहीं पढ़ी जा सकी। रीडिंग लिखें।",
            ocrOffline: "इंटरनेट नहीं है। रीडिंग लिखें।", ocrBusy: "फ़ोटो पढ़ी जा रही है…", confirmStart: "पक्का करें और शुरू करें",
            completeTitle: "काम पूरा करें", endReading: "आख़िरी आवर-मीटर रीडिंग", startedAt: "शुरुआती रीडिंग {v}", endPhoto: "आख़िरी मीटर की फ़ोटो",
            fieldPhoto: "खेत की फ़ोटो", acresCovered: "जोते गए एकड़", confirmComplete: "पक्का करें और पूरा करें",
            walk: "खेत की सीमा पर चलें", walkStart: "चलना शुरू करें", walkStop: "रोकें", walkUndo: "पिछला हटाएँ", walkReset: "फिर से शुरू", walkAdd: "यहाँ का बिंदु जोड़ें",
            walkPoints: "{n} बिंदु", walkAccuracy: "सटीकता {m} मी", walkNoFix: "GPS का इंतज़ार…", walkNeed: "किनारे पर चलें और कम से कम 3 बिंदु जोड़ें।",
            walkArea: "लगभग {a} एकड़", walkUnsupported: "इस फ़ोन से GPS लोकेशन नहीं मिल सकती।", walkHelp: "खेत के किनारे-किनारे एक चक्कर लगाएँ। चलते हुए बिंदु जुड़ते जाएँगे।",
            useLocation: "मेरी लोकेशन जोड़ें",
            dieselTitle: "डीज़ल भरा", litres: "लीटर", amount: "रकम (₹)", forJob: "किस काम के लिए (वैकल्पिक)", noJob: "कोई काम नहीं", saveFill: "सहेजें",
            breakdownTitle: "खराबी बताएँ", fault: "क्या खराबी है?", sendReport: "रिपोर्ट भेजें", chooseMachine: "मशीन चुनें",
            queued: "सहेज लिया। इंटरनेट आने पर सिंक होगा।", synced: "{n} सिंक हुए।", syncFailed: "{n} सहेजे नहीं जा सके। ध्यान दें वाला हिस्सा देखें।",
            attention: "ध्यान दें", retry: "फिर कोशिश", discard: "हटाएँ", locationSaved: "लोकेशन सहेजी गई।", locationFailed: "आपकी लोकेशन नहीं मिली।",
            typeStart: "काम शुरू", typeComplete: "काम पूरा", typeDiesel: "डीज़ल", typeBreakdown: "खराबी", typeLocation: "लोकेशन",
            needReading: "आवर-मीटर रीडिंग लिखें।", needAcres: "जोते गए एकड़ लिखें।", needLitres: "लीटर और रकम लिखें।", needMachine: "मशीन चुनें।", needFault: "खराबी बताएँ।",
            lowerReading: "आख़िरी रीडिंग शुरुआती रीडिंग ({v}) से कम है।", discardAll: "{n} काम सिंक नहीं हुए और मिट जाएँगे। फिर भी लॉग आउट करें?",
            install: "ऐप इंस्टॉल करें", installTitle: "KhetSaathi इंस्टॉल करें", installIosSteps: "Safari में शेयर बटन (तीर वाला चौकोर) दबाएँ, फिर \"Add to Home Screen\" चुनें।",
            installDone: "इंस्टॉल हो गया। होम स्क्रीन से KhetSaathi खोलें।",
            installWhy: "KhetSaathi को इस फ़ोन पर इंस्टॉल करें, ताकि होम स्क्रीन से खुले और बिना इंटरनेट भी चले।", notNow: "अभी नहीं",
            farmerConfirm: "किसान की पुष्टि", typeFarmer_confirm: "किसान की पुष्टि", bill: "बिल", hours: "कुल घंटे",
            confirmTitle: "किसान की पुष्टि", confirmHand: "यह स्क्रीन किसान को दें।", confirmYes: "हाँ, सही है — दस्तखत करें",
            confirmNo: "नहीं, मैं सहमत नहीं", confirmLater: "छोड़ें — किसान बाद में पुष्टि करेंगे", billLater: "सिंक के बाद दिखेगा",
            signHere: "किसान, यहाँ दस्तखत करें", clearSign: "मिटाएँ", submitSign: "भेजें", back: "वापस",
            signNeeded: "पहले किसान से दस्तखत करवाएँ।", reasonLabel: "किसान क्यों सहमत नहीं हैं?", reasonNeeded: "कारण लिखें।",
            sendDispute: "आपत्ति भेजें", confirmedByFarmer: "किसान ने पुष्टि की ✓", disputedByFarmer: "आपत्ति दर्ज", awaitingFarmer: "किसान की पुष्टि बाकी",
        },
    };

    var lang = "en";
    try { lang = localStorage.getItem("ks.lang") || ((navigator.language || "").slice(0, 2) === "hi" ? "hi" : "en"); } catch (e) { /* storage blocked */ }

    var state = { scope: "today", jobs: [], queue: [], online: navigator.onLine !== false, stale: false, authNeeded: false, machines: [], busy: false };
    var el = {};

    function t(key, vars) {
        var text = (TEXT[lang] && TEXT[lang][key]) || TEXT.en[key] || key;
        Object.keys(vars || {}).forEach(function (name) { text = text.split("{" + name + "}").join(vars[name]); });
        return text;
    }
    function esc(value) {
        return String(value === null || value === undefined ? "" : value).replace(/[&<>"']/g, function (c) {
            return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
        });
    }
    function $(selector, root) { return (root || document).querySelector(selector); }
    function csrf() {
        var match = document.cookie.match(/(?:^|; )csrftoken=([^;]+)/);
        if (match) return decodeURIComponent(match[1]);
        var meta = $('meta[name="csrf-token"]');
        return meta ? meta.content : "";
    }
    function store(key, value) { try { if (value === undefined) return JSON.parse(localStorage.getItem(key)); localStorage.setItem(key, JSON.stringify(value)); } catch (e) { return null; } }

    function toast(message, danger) {
        var box = document.createElement("div");
        box.className = "toast" + (danger ? " toast--error" : "");
        box.innerHTML = "<p></p>";
        box.firstChild.textContent = message;
        el.toasts.appendChild(box);
        setTimeout(function () { box.remove(); }, danger ? 8000 : 4500);
    }

    /* ---------- data ---------- */

    async function getJson(path, cacheKey) {
        try {
            var response = await fetch(API + path, { credentials: "same-origin", headers: { Accept: "application/json" } });
            if (response.status === 401 || response.status === 403) { state.authNeeded = true; throw new Error("auth"); }
            if (!response.ok) throw new Error("http " + response.status);
            var data = await response.json();
            var fromCache = response.headers.get("X-KS-Cache") === "1";
            state.online = !fromCache;
            if (!fromCache) store(cacheKey, data);
            return { data: data, stale: fromCache };
        } catch (e) {
            if (e.message !== "auth") state.online = false;
            var saved = store(cacheKey);
            if (saved) return { data: saved, stale: true };
            throw e;
        }
    }

    async function loadJobs() {
        el.jobs.setAttribute("aria-busy", "true");
        try {
            var result = await getJson("jobs/?scope=" + state.scope, "ks.jobs." + state.scope);
            state.jobs = result.data.jobs || [];
            state.stale = result.stale;
        } catch (e) { state.jobs = []; state.stale = false; }
        el.jobs.removeAttribute("aria-busy");
        render();
    }

    async function loadMachines() {
        try { state.machines = (await getJson("machines/", "ks.machines")).data.machines || []; } catch (e) { /* keep what we have */ }
    }

    async function refreshQueue() { state.queue = await KSQueue.list(); }

    function pendingFor(assignmentId) {
        return state.queue.filter(function (a) { return a.assignmentId === assignmentId && a.status === "pending"; });
    }

    /* The list shows what the server says plus what is still waiting in the queue. */
    function effective(job) {
        var waiting = pendingFor(job.assignment_id);
        var has = function (type) { return waiting.some(function (a) { return a.type === type; }); };
        var status = job.status;
        if (has("complete")) status = "COMPLETED";
        else if (has("start") && status === "SCHEDULED") status = "IN_PROGRESS";
        return { status: status, waiting: waiting.length, startReading: job.start_meter || (waiting.filter(function (a) { return a.type === "start"; })[0] || { payload: {} }).payload.reading || null };
    }

    /* Farmer answer: a queued answer shows before it reaches the server. */
    function confirmState(job) {
        var queued = pendingFor(job.assignment_id).filter(function (a) { return a.type === "farmer_confirm"; });
        if (queued.length) return queued[queued.length - 1].payload.decision === "confirm" ? "CONFIRMED" : "DISPUTED";
        return job.farmer_confirmation || "PENDING";
    }

    /* Figures for the farmer's screen: from the server, or from the queued complete while offline. */
    function completionFacts(job) {
        var queuedEnd = pendingFor(job.assignment_id).filter(function (a) { return a.type === "complete"; })[0];
        var pending = queuedEnd ? queuedEnd.payload : {};
        var start = job.start_meter, end = job.end_meter || pending.end_reading || null;
        var acres = job.acres_covered || pending.acres || null;
        var hours = start !== null && start !== undefined && end ? (Number(end) - Number(start)).toFixed(2) : null;
        return { machine: job.machine.name, hours: hours, acres: acres, bill: job.bill_total || null };
    }

    /* ---------- render ---------- */

    function applyStaticText() {
        document.documentElement.lang = lang;
        document.querySelectorAll("[data-i18n]").forEach(function (node) { node.textContent = t(node.getAttribute("data-i18n")); });
        el.lang.textContent = lang === "en" ? "हिन्दी" : "English";
    }

    function formatSlot(job) {
        var locale = lang === "hi" ? "hi-IN" : "en-IN";
        var start = new Date(job.scheduled_start), end = new Date(job.scheduled_end);
        var day = start.toLocaleDateString(locale, { weekday: "short", day: "numeric", month: "short" });
        var time = { hour: "2-digit", minute: "2-digit" };
        return day + ", " + start.toLocaleTimeString(locale, time) + " – " + end.toLocaleTimeString(locale, time);
    }

    function jobCard(job) {
        var info = effective(job), status = info.status;
        var actions = "";
        if (status === "SCHEDULED") actions += '<button class="btn btn-primary" type="button" data-act="start">' + esc(t("start")) + "</button>";
        if (status === "IN_PROGRESS") {
            actions += '<button class="btn btn-primary" type="button" data-act="complete">' + esc(t("complete")) + "</button>" +
                '<button class="btn" type="button" data-act="location">' + esc(t("shareLocation")) + "</button>" +
                '<button class="btn" type="button" data-act="diesel">' + esc(t("dieselShort")) + "</button>";
        }
        var farmer = "";
        if (status === "COMPLETED") {
            var answer = confirmState(job);
            var label = answer === "CONFIRMED" ? t("confirmedByFarmer") : answer === "DISPUTED" ? t("disputedByFarmer") : t("awaitingFarmer");
            farmer = '<p class="op-farmer op-farmer--' + answer.toLowerCase() + '">' + esc(label) + "</p>";
            if (answer === "PENDING") actions += '<button class="btn btn-primary" type="button" data-act="confirm">' + esc(t("farmerConfirm")) + "</button>";
        }
        var meter = info.startReading ? "<div><dt>" + esc(t("meter")) + "</dt><dd>" + esc(info.startReading) + (job.end_meter ? " → " + esc(job.end_meter) : "") + "</dd></div>" : "";
        return '<article class="op-job" data-aid="' + job.assignment_id + '">' +
            '<header class="op-job-head"><h2>' + esc(job.farmer.name) + "</h2>" +
            '<span class="op-status op-status--' + esc(status.toLowerCase()) + '">' + esc(t("st_" + status)) + "</span></header>" +
            (info.waiting ? '<p class="op-pending">⟳ ' + esc(t("pending")) + "</p>" : "") + farmer +
            '<a class="op-call" href="tel:' + esc(job.farmer.phone) + '">☎ ' + esc(job.farmer.phone) + "</a>" +
            "<dl class=\"op-facts\"><div><dt>" + esc(t("village")) + "</dt><dd>" + esc(job.village.name) + "</dd></div>" +
            "<div><dt>" + esc(t("machine")) + "</dt><dd>" + esc(job.machine.name) + "</dd></div>" +
            "<div><dt>" + esc(t("slot")) + "</dt><dd>" + esc(formatSlot(job)) + "</dd></div>" +
            "<div><dt>" + esc(t("area")) + "</dt><dd>" + esc(job.area_acres) + " " + esc(t("acres")) + "</dd></div>" + meter +
            (job.bill_total ? "<div><dt>" + esc(t("bill")) + "</dt><dd>₹" + esc(job.bill_total) + "</dd></div>" : "") + "</dl>" +
            (actions ? '<div class="op-actions">' + actions + "</div>" : "") + "</article>";
    }

    function render() {
        el.jobs.innerHTML = state.jobs.length ? state.jobs.map(jobCard).join("") : '<p class="op-empty">' + esc(t("noJobs")) + "</p>";
        el.stale.hidden = !state.stale;
        el.stale.textContent = t("lastSaved");
        document.querySelectorAll(".op-tabs [role=tab]").forEach(function (tab) {
            tab.setAttribute("aria-selected", tab.dataset.scope === state.scope ? "true" : "false");
        });
        renderBanner();
        renderAttention();
    }

    function renderBanner() {
        var pending = state.queue.filter(function (a) { return a.status === "pending"; }).length;
        var parts = [];
        if (!state.online) parts.push(t("offline"));
        if (pending) parts.push(pending === 1 ? t("waiting1") : t("waiting", { n: pending }));
        if (state.authNeeded && pending) parts.push(t("signIn"));
        el.banner.hidden = !parts.length;
        el.bannerText.textContent = parts.join(" · ");
        el.banner.classList.toggle("op-banner--offline", !state.online);
        el.sync.hidden = !pending;
        el.sync.disabled = state.busy;
        if (state.authNeeded && pending) {
            var link = document.createElement("a");
            link.className = "btn";
            link.href = "/login/?next=/operator/";
            link.textContent = t("signInLink");
            if (!el.banner.querySelector("a")) el.banner.appendChild(link);
        }
    }

    function renderAttention() {
        var failed = state.queue.filter(function (a) { return a.status === "failed"; });
        el.attention.hidden = !failed.length;
        if (!failed.length) { el.attention.innerHTML = ""; return; }
        el.attention.innerHTML = "<h2 class=\"h2\">" + esc(t("attention")) + "</h2>" + failed.map(function (a) {
            return '<div class="op-fail" data-seq="' + a.seq + '"><div><strong>' + esc(t("type" + a.type.charAt(0).toUpperCase() + a.type.slice(1))) + "</strong><p>" + esc(a.error) + "</p></div>" +
                '<div class="op-fail-actions"><button class="btn" type="button" data-fix="retry">' + esc(t("retry")) + '</button><button class="btn btn-ghost" type="button" data-fix="discard">' + esc(t("discard")) + "</button></div></div>";
        }).join("");
    }

    /* ---------- sync ---------- */

    function post(path, body, row) {
        var headers = { "X-CSRFToken": csrf(), "X-Client-Action": row.uuid, Accept: "application/json" };
        if (!(body instanceof FormData)) { headers["Content-Type"] = "application/json"; body = JSON.stringify(body); }
        return fetch(API + path, { method: "POST", credentials: "same-origin", headers: headers, body: body });
    }

    /* A job started offline has no id yet; find it once the start has reached the server. */
    async function resolveJobId(row) {
        if (row.jobId) return row.jobId;
        if (!row.assignmentId) return null;
        for (var scope of ["active", "completed"]) {
            var response = await fetch(API + "jobs/?scope=" + scope, { credentials: "same-origin", headers: { Accept: "application/json" } });
            if (response.status === 401 || response.status === 403) { var auth = new Error("auth"); auth.ksRetryLater = true; throw auth; }
            if (!response.ok) { var later = new Error("server"); later.ksRetryLater = true; throw later; }
            var jobs = (await response.json()).jobs || [];
            for (var job of jobs) if (job.assignment_id === row.assignmentId && job.job_id) return job.job_id;
        }
        return null;
    }
    function failed(message) { var e = new Error(message); e.ksFailed = true; return e; }

    async function send(row) {
        var p = row.payload, f = row.files, body, jobId;
        if (row.type === "start") {
            body = new FormData();
            body.append("reading", p.reading);
            body.append("confirm", "true");
            if (p.latitude !== undefined) { body.append("latitude", p.latitude); body.append("longitude", p.longitude); }
            if (f.photo) body.append("photo", f.photo, "meter.jpg");
            return post("assignments/" + row.assignmentId + "/start/", body, row);
        }
        if (row.type === "complete") {
            jobId = await resolveJobId(row);
            if (!jobId) throw failed(lang === "hi" ? "यह काम सर्वर पर नहीं मिला।" : "This job was not found on the server.");
            body = new FormData();
            body.append("end_reading", p.end_reading);
            body.append("acres", p.acres);
            body.append("confirm", "true");
            if (p.latitude !== undefined) { body.append("latitude", p.latitude); body.append("longitude", p.longitude); }
            if (f.end_photo) body.append("end_photo", f.end_photo, "end-meter.jpg");
            if (f.field_photo) body.append("field_photo", f.field_photo, "field.jpg");
            return post("jobs/" + jobId + "/complete/", body, row);
        }
        if (row.type === "location") {
            jobId = await resolveJobId(row);
            if (!jobId) throw failed("no job");
            return post("jobs/" + jobId + "/location/", p, row);
        }
        if (row.type === "diesel") {
            var data = Object.assign({}, p);
            if (!data.job_id && row.assignmentId) { var found = await resolveJobId(row); if (found) data.job_id = found; }
            return post("diesel/", data, row);
        }
        if (row.type === "farmer_confirm") {
            jobId = await resolveJobId(row);
            if (!jobId) throw failed(lang === "hi" ? "यह काम सर्वर पर नहीं मिला।" : "This job was not found on the server.");
            body = new FormData();
            body.append("decision", p.decision);
            if (p.reason) body.append("reason", p.reason);
            if (f.signature) body.append("signature", f.signature, "signature.png");
            return post("jobs/" + jobId + "/farmer-confirm/", body, row);
        }
        if (row.type === "breakdown") return post("breakdowns/", p, row);
        throw failed("Unknown action " + row.type);
    }

    async function sync(quiet) {
        if (state.busy) return;
        state.busy = true;
        renderBanner();
        var result;
        try {
            result = await KSQueue.sync(send);
        } catch (e) { result = { sent: 0, failed: 0, stopped: "network" }; }
        state.busy = false;
        state.online = result.stopped !== "network";
        state.authNeeded = result.stopped === "auth";
        await refreshQueue();
        if (result.sent) { toast(t("synced", { n: result.sent })); await loadJobs(); }
        if (result.failed) toast(t("syncFailed", { n: result.failed }), true);
        render();
        return result;
    }

    async function enqueue(action) {
        await KSQueue.add(action);
        await refreshQueue();
        render();
        if (state.online && navigator.onLine !== false) {
            var result = await sync(true);
            if (result && result.stopped === "network") toast(t("queued"));
        } else {
            toast(t("queued"));
        }
    }

    /* ---------- sheets and forms ---------- */

    var sheetCleanup = null;
    function openSheet(title, bodyHtml) {
        closeSheet();
        el.sheet.innerHTML = '<form class="dialog-body op-form" novalidate><h2 id="op-sheet-title">' + esc(title) + "</h2>" + bodyHtml + "</form>";
        el.sheet.showModal();
        return $("form", el.sheet);
    }
    function closeSheet() {
        if (sheetCleanup) { sheetCleanup(); sheetCleanup = null; }
        if (el.sheet.open) el.sheet.close();
    }
    function field(name, label, inner, hint) {
        return '<label class="op-field"><span>' + esc(label) + "</span>" + inner + (hint ? '<small id="' + name + '-hint">' + esc(hint) + "</small>" : "") + "</label>";
    }
    function formError(form, message) {
        var box = $(".op-error", form);
        if (!box) { box = document.createElement("p"); box.className = "op-error"; box.setAttribute("role", "alert"); form.insertBefore(box, $(".dialog-foot", form)); }
        box.textContent = message;
    }
    function foot(primary) {
        return '<div class="dialog-foot"><button class="btn" type="button" data-close>' + esc(t("cancel")) + '</button><button class="btn btn-primary" type="submit">' + esc(primary) + "</button></div>";
    }

    async function compress(file) {
        try {
            var bitmap = await createImageBitmap(file);
            var scale = Math.min(1, 1600 / Math.max(bitmap.width, bitmap.height));
            var canvas = document.createElement("canvas");
            canvas.width = Math.round(bitmap.width * scale); canvas.height = Math.round(bitmap.height * scale);
            canvas.getContext("2d").drawImage(bitmap, 0, 0, canvas.width, canvas.height);
            return await new Promise(function (resolve) { canvas.toBlob(function (blob) { resolve(blob || file); }, "image/jpeg", 0.82); });
        } catch (e) { return file; }
    }

    function currentFix(timeout) {
        return new Promise(function (resolve) {
            if (!navigator.geolocation) { resolve(null); return; }
            navigator.geolocation.getCurrentPosition(function (pos) {
                resolve({ latitude: pos.coords.latitude.toFixed(6), longitude: pos.coords.longitude.toFixed(6) });
            }, function () { resolve(null); }, { enableHighAccuracy: true, timeout: timeout || 8000, maximumAge: 30000 });
        });
    }

    function jobByAid(aid) { return state.jobs.filter(function (j) { return j.assignment_id === aid; })[0]; }

    // Sends a compressed meter photo to the AI reader and fills `input` with the reading.
    // The operator still checks and edits the number before submitting (confirm-and-edit).
    async function readMeter(photo, input, ocr) {
        if (!navigator.onLine) { ocr.textContent = t("ocrOffline"); return; }
        ocr.textContent = t("ocrBusy");
        try {
            var body = new FormData();
            body.append("photo", photo, "meter.jpg");
            var response = await fetch(API + "meter-read/", { method: "POST", credentials: "same-origin", headers: { "X-CSRFToken": csrf() }, body: body });
            var data = response.ok ? await response.json() : null;
            if (data && data.reading) {
                input.value = data.reading; input.focus(); input.select();
                ocr.textContent = t("ocrReading", { v: data.reading });
            } else ocr.textContent = t("ocrFailed");
        } catch (e) { ocr.textContent = t("ocrOffline"); }
    }

    function openStart(job) {
        var form = openSheet(t("startTitle") + " · " + job.farmer.name,
            field("photo", t("meterPhoto"), '<input type="file" name="photo" accept="image/*" capture="environment">') +
            '<p class="op-ocr" id="ocr" role="status"></p>' +
            field("reading", t("meterReading"), '<input name="reading" inputmode="decimal" autocomplete="off" required>', t("readingHint")) +
            '<label class="op-check"><input type="checkbox" name="gps" checked> ' + esc(t("useLocation")) + "</label>" + foot(t("confirmStart")));
        var photo = null, ocr = $("#ocr", form);
        $("[name=photo]", form).addEventListener("change", async function (event) {
            var file = event.target.files[0];
            photo = null; ocr.textContent = "";
            if (!file) return;
            photo = await compress(file);
            await readMeter(photo, $("[name=reading]", form), ocr);
        });
        form.addEventListener("submit", async function (event) {
            event.preventDefault();
            var reading = $("[name=reading]", form).value.trim().replace(",", ".");
            if (!/^\d+(\.\d{1,2})?$/.test(reading)) { formError(form, t("needReading")); return; }
            var payload = { reading: reading };
            if ($("[name=gps]", form).checked) { var fix = await currentFix(); if (fix) Object.assign(payload, fix); }
            closeSheet();
            await enqueue({ type: "start", assignmentId: job.assignment_id, jobId: job.job_id, payload: payload, files: photo ? { photo: photo } : {} });
        });
    }

    function openComplete(job) {
        var info = effective(job);
        var form = openSheet(t("completeTitle") + " · " + job.farmer.name,
            field("end_reading", t("endReading"), '<input name="end_reading" inputmode="decimal" autocomplete="off" required>', info.startReading ? t("startedAt", { v: info.startReading }) : "") +
            field("end_photo", t("endPhoto"), '<input type="file" name="end_photo" accept="image/*" capture="environment">') +
            '<p class="op-ocr" id="ocr-end" role="status"></p>' +
            field("field_photo", t("fieldPhoto"), '<input type="file" name="field_photo" accept="image/*" capture="environment">') +
            field("acres", t("acresCovered"), '<input name="acres" inputmode="decimal" autocomplete="off" required>', t("area") + ": " + job.area_acres + " " + t("acres")) +
            '<div class="op-walk" id="walk"></div>' +
            '<label class="op-check"><input type="checkbox" name="gps" checked> ' + esc(t("useLocation")) + "</label>" + foot(t("confirmComplete")));
        var photos = {};
        ["end_photo", "field_photo"].forEach(function (name) {
            $("[name=" + name + "]", form).addEventListener("change", async function (event) {
                var file = event.target.files[0];
                photos[name] = file ? await compress(file) : null;
                if (name === "end_photo") {
                    var ocrEnd = $("#ocr-end", form);
                    ocrEnd.textContent = "";
                    if (photos.end_photo) await readMeter(photos.end_photo, $("[name=end_reading]", form), ocrEnd);
                }
            });
        });
        var walker = mountWalker($("#walk", form), $("[name=acres]", form));
        sheetCleanup = walker.stop;
        form.addEventListener("submit", async function (event) {
            event.preventDefault();
            var end = $("[name=end_reading]", form).value.trim().replace(",", ".");
            var acres = $("[name=acres]", form).value.trim().replace(",", ".");
            if (!/^\d+(\.\d{1,2})?$/.test(end)) { formError(form, t("needReading")); return; }
            if (!/^\d+(\.\d{1,2})?$/.test(acres) || Number(acres) <= 0) { formError(form, t("needAcres")); return; }
            if (info.startReading && Number(end) < Number(info.startReading)) { formError(form, t("lowerReading", { v: info.startReading })); return; }
            var payload = { end_reading: end, acres: acres };
            if ($("[name=gps]", form).checked) { var fix = await currentFix(); if (fix) Object.assign(payload, fix); }
            var files = {};
            if (photos.end_photo) files.end_photo = photos.end_photo;
            if (photos.field_photo) files.field_photo = photos.field_photo;
            closeSheet();
            await enqueue({ type: "complete", assignmentId: job.assignment_id, jobId: job.job_id, payload: payload, files: files });
            // Hand the phone to the farmer. A complete that failed to save leaves the job open, so no screen.
            var after = jobByAid(job.assignment_id) || job;
            if (effective(after).status === "COMPLETED") openFarmerConfirm(after);
        });
    }

    /* Walk the field edge: collect GPS points, show how many and how accurate, and fill the acres box. */
    function mountWalker(box, acresInput) {
        var points = [], lastFix = null, watchId = null;
        box.innerHTML = '<button class="btn" type="button" data-walk="toggle">' + esc(t("walk")) + "</button>" +
            '<div class="op-walk-panel" hidden><p class="op-walk-help">' + esc(t("walkHelp")) + '</p><p class="op-walk-stats" role="status"></p>' +
            '<div class="op-walk-buttons"><button class="btn btn-primary" type="button" data-walk="run"></button>' +
            '<button class="btn" type="button" data-walk="add">' + esc(t("walkAdd")) + '</button>' +
            '<button class="btn" type="button" data-walk="undo">' + esc(t("walkUndo")) + '</button>' +
            '<button class="btn" type="button" data-walk="reset">' + esc(t("walkReset")) + "</button></div></div>";
        var panel = $(".op-walk-panel", box), stats = $(".op-walk-stats", box), run = $("[data-walk=run]", box);

        function acres() { return window.KSArea.acresFromPoints(points); }
        function paint() {
            var area = acres();
            run.textContent = watchId === null ? t("walkStart") : t("walkStop");
            stats.textContent = [t("walkPoints", { n: points.length }), lastFix ? t("walkAccuracy", { m: Math.round(lastFix.acc) }) : t("walkNoFix"),
                area !== null ? t("walkArea", { a: area.toFixed(2) }) : t("walkNeed")].join(" · ");
        }
        function onFix(pos) {
            lastFix = { lat: pos.coords.latitude, lng: pos.coords.longitude, acc: pos.coords.accuracy };
            var prev = points[points.length - 1];
            if (lastFix.acc <= MAX_FIX_ACCURACY_M && (!prev || window.KSArea.distanceMetres(prev, lastFix) >= MIN_STEP_M)) points.push({ lat: lastFix.lat, lng: lastFix.lng });
            paint();
        }
        function start() {
            if (!navigator.geolocation) { stats.textContent = t("walkUnsupported"); return; }
            watchId = navigator.geolocation.watchPosition(onFix, function () { lastFix = null; paint(); }, { enableHighAccuracy: true, maximumAge: 0, timeout: 20000 });
            paint();
        }
        function stop() {
            if (watchId !== null) { navigator.geolocation.clearWatch(watchId); watchId = null; }
            var area = acres();
            if (area !== null) acresInput.value = area.toFixed(2);
            paint();
        }
        box.addEventListener("click", function (event) {
            var action = event.target.closest("[data-walk]");
            if (!action) return;
            var what = action.dataset.walk;
            if (what === "toggle") { panel.hidden = !panel.hidden; paint(); }
            else if (what === "run") { if (watchId === null) start(); else stop(); }
            else if (what === "add") { if (lastFix) { points.push({ lat: lastFix.lat, lng: lastFix.lng }); } paint(); if (watchId === null && acres() !== null) acresInput.value = acres().toFixed(2); }
            else if (what === "undo") { points.pop(); if (watchId === null && acres() !== null) acresInput.value = acres().toFixed(2); paint(); }
            else if (what === "reset") { points = []; paint(); }
        });
        return { stop: function () { if (watchId !== null) navigator.geolocation.clearWatch(watchId); watchId = null; } };
    }

    /* Farmer's screen: summary, then Yes (signature) or No (reason). Skip leaves the job Awaiting farmer. */
    function openFarmerConfirm(job) {
        var facts = completionFacts(job);
        var rows = "<div><dt>" + esc(t("machine")) + "</dt><dd>" + esc(facts.machine) + "</dd></div>" +
            "<div><dt>" + esc(t("hours")) + "</dt><dd>" + esc(facts.hours !== null ? facts.hours : "—") + "</dd></div>" +
            "<div><dt>" + esc(t("acres")) + "</dt><dd>" + esc(facts.acres !== null ? facts.acres : "—") + "</dd></div>" +
            "<div><dt>" + esc(t("bill")) + "</dt><dd>" + (facts.bill ? "₹" + esc(facts.bill) : esc(t("billLater"))) + "</dd></div>";
        openSheet(t("confirmTitle") + " · " + job.farmer.name,
            '<p class="op-hand">' + esc(t("confirmHand")) + '</p><dl class="op-facts op-facts--big">' + rows + "</dl>" +
            '<div class="op-decide"><button class="btn btn-primary op-big" type="button" data-decide="yes">' + esc(t("confirmYes")) + "</button>" +
            '<button class="btn op-big" type="button" data-decide="no">' + esc(t("confirmNo")) + "</button></div>" +
            '<div class="dialog-foot"><button class="btn btn-ghost" type="button" data-close>' + esc(t("confirmLater")) + "</button></div>");
        $("[data-decide=yes]", el.sheet).addEventListener("click", function () { openSignPad(job); });
        $("[data-decide=no]", el.sheet).addEventListener("click", function () { openDispute(job); });
    }

    function openSignPad(job) {
        var form = openSheet(t("confirmTitle") + " · " + job.farmer.name,
            '<p>' + esc(t("signHere")) + '</p><canvas class="op-sign" width="600" height="240" aria-label="' + esc(t("signHere")) + '"></canvas>' +
            '<div class="dialog-foot"><button class="btn" type="button" data-sign="back">' + esc(t("back")) + '</button>' +
            '<button class="btn" type="button" data-sign="clear">' + esc(t("clearSign")) + '</button>' +
            '<button class="btn btn-primary" type="button" data-sign="submit">' + esc(t("submitSign")) + "</button></div>");
        var canvas = $(".op-sign", form), ctx = canvas.getContext("2d"), drawing = false, inked = false;
        canvas.style.touchAction = "none";
        ctx.lineWidth = 3; ctx.lineCap = "round"; ctx.strokeStyle = "#1d2b1f";
        function point(event) {
            var box = canvas.getBoundingClientRect();
            return { x: (event.clientX - box.left) * canvas.width / box.width, y: (event.clientY - box.top) * canvas.height / box.height };
        }
        canvas.addEventListener("pointerdown", function (event) {
            drawing = true; inked = true; canvas.setPointerCapture(event.pointerId);
            var p = point(event); ctx.beginPath(); ctx.moveTo(p.x, p.y);
        });
        canvas.addEventListener("pointermove", function (event) {
            if (!drawing) return;
            var p = point(event); ctx.lineTo(p.x, p.y); ctx.stroke();
        });
        ["pointerup", "pointercancel"].forEach(function (name) { canvas.addEventListener(name, function () { drawing = false; }); });
        $("[data-sign=back]", form).addEventListener("click", function () { openFarmerConfirm(job); });
        $("[data-sign=clear]", form).addEventListener("click", function () { ctx.clearRect(0, 0, canvas.width, canvas.height); inked = false; });
        $("[data-sign=submit]", form).addEventListener("click", function () {
            if (!inked) { formError(form, t("signNeeded")); return; }
            canvas.toBlob(async function (blob) {
                closeSheet();
                if (blob) await enqueue({ type: "farmer_confirm", assignmentId: job.assignment_id, jobId: job.job_id, payload: { decision: "confirm" }, files: { signature: blob } });
            }, "image/png");
        });
    }

    function openDispute(job) {
        var form = openSheet(t("confirmTitle") + " · " + job.farmer.name,
            field("reason", t("reasonLabel"), '<textarea name="reason" maxlength="500" required></textarea>') +
            '<div class="dialog-foot"><button class="btn" type="button" data-back>' + esc(t("back")) + '</button>' +
            '<button class="btn btn-primary" type="button" data-send-dispute>' + esc(t("sendDispute")) + "</button></div>");
        $("[data-back]", form).addEventListener("click", function () { openFarmerConfirm(job); });
        $("[data-send-dispute]", form).addEventListener("click", async function () {
            var reason = $("[name=reason]", form).value.trim();
            if (!reason) { formError(form, t("reasonNeeded")); return; }
            closeSheet();
            await enqueue({ type: "farmer_confirm", assignmentId: job.assignment_id, jobId: job.job_id, payload: { decision: "dispute", reason: reason } });
        });
    }

    function machineOptions(selected) {
        var seen = {}, rows = [];
        state.jobs.concat(store("ks.jobs.today") ? store("ks.jobs.today").jobs : [], store("ks.jobs.active") ? store("ks.jobs.active").jobs : []).forEach(function (j) {
            if (!seen[j.machine.id]) { seen[j.machine.id] = 1; rows.push(j.machine); }
        });
        state.machines.forEach(function (m) { if (!seen[m.id]) { seen[m.id] = 1; rows.push(m); } });
        return '<option value="">' + esc(t("chooseMachine")) + "</option>" + rows.map(function (m) {
            return '<option value="' + m.id + '"' + (String(m.id) === String(selected) ? " selected" : "") + ">" + esc(m.name) + "</option>";
        }).join("");
    }

    function openDiesel(job) {
        var active = (store("ks.jobs.active") ? store("ks.jobs.active").jobs : []).concat(state.jobs).filter(function (j, i, all) {
            return j.job_id && j.status === "IN_PROGRESS" && all.findIndex(function (x) { return x.job_id === j.job_id; }) === i;
        });
        var form = openSheet(t("dieselTitle"),
            field("machine", t("machine"), '<select name="machine_id" required>' + machineOptions(job && job.machine.id) + "</select>") +
            field("job", t("forJob"), '<select name="job_id"><option value="">' + esc(t("noJob")) + "</option>" + active.map(function (j) {
                return '<option value="' + j.job_id + '" data-machine="' + j.machine.id + '"' + (job && job.job_id === j.job_id ? " selected" : "") + ">" + esc(j.farmer.name + " · " + j.machine.name) + "</option>";
            }).join("") + "</select>") +
            field("litres", t("litres"), '<input name="litres" inputmode="decimal" autocomplete="off" required>') +
            field("cost", t("amount"), '<input name="cost" inputmode="decimal" autocomplete="off" required>') + foot(t("saveFill")));
        form.addEventListener("submit", async function (event) {
            event.preventDefault();
            var machine = $("[name=machine_id]", form).value, jobId = $("[name=job_id]", form).value;
            var litres = $("[name=litres]", form).value.trim().replace(",", "."), cost = $("[name=cost]", form).value.trim().replace(",", ".");
            if (!machine) { formError(form, t("needMachine")); return; }
            if (!/^\d+(\.\d{1,2})?$/.test(litres) || !/^\d+(\.\d{1,2})?$/.test(cost) || Number(litres) <= 0) { formError(form, t("needLitres")); return; }
            var payload = { machine_id: Number(machine), litres: litres, cost: cost, filled_at: new Date().toISOString() };
            if (jobId) payload.job_id = Number(jobId);
            // A job started offline has no id yet; the queue finds it by assignment when it syncs.
            var pendingJob = job && !job.job_id ? job.assignment_id : null;
            closeSheet();
            await enqueue({ type: "diesel", assignmentId: pendingJob, payload: payload });
        });
    }

    function openBreakdown() {
        var form = openSheet(t("breakdownTitle"),
            field("machine", t("machine"), '<select name="machine_id" required>' + machineOptions() + "</select>") +
            field("description", t("fault"), '<textarea name="description" maxlength="500" required></textarea>') + foot(t("sendReport")));
        form.addEventListener("submit", async function (event) {
            event.preventDefault();
            var machine = $("[name=machine_id]", form).value, text = $("[name=description]", form).value.trim();
            if (!machine) { formError(form, t("needMachine")); return; }
            if (!text) { formError(form, t("needFault")); return; }
            closeSheet();
            await enqueue({ type: "breakdown", payload: { machine_id: Number(machine), description: text } });
        });
    }

    async function shareLocation(job) {
        var fix = await currentFix(15000);
        if (!fix) { toast(t("locationFailed"), true); return; }
        await enqueue({ type: "location", assignmentId: job.assignment_id, jobId: job.job_id, payload: fix, bestEffort: true });
    }

    /* ---------- wiring ---------- */

    async function logOut(event) {
        event.preventDefault();
        var form = event.currentTarget;
        var pending = state.queue.filter(function (a) { return a.status === "pending"; }).length;
        if (pending && !window.confirm(t("discardAll", { n: pending }))) return;
        // Whatever is still queued belongs to this operator, so it goes with the session.
        for (var row of await KSQueue.list()) await KSQueue.remove(row.seq);
        try {
            Object.keys(localStorage).filter(function (k) { return k.indexOf("ks.jobs.") === 0 || k === "ks.machines"; }).forEach(function (k) { localStorage.removeItem(k); });
            if (navigator.serviceWorker && navigator.serviceWorker.controller) navigator.serviceWorker.controller.postMessage({ type: "clear" });
        } catch (e) { /* best effort */ }
        form.submit();
    }

    /* ---------- install (home screen) ---------- */

    function installDismissed() {
        try { return sessionStorage.getItem("ks.installDismissed") === "1"; } catch (e) { return false; }
    }
    function dismissInstall() {
        try { sessionStorage.setItem("ks.installDismissed", "1"); } catch (e) { /* storage blocked */ }
    }

    function setupInstall() {
        var button = $("#op-install");
        if (!button) return;
        var standalone = (window.matchMedia && matchMedia("(display-mode: standalone)").matches) || navigator.standalone === true;
        if (standalone) return;
        var isIos = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
        var autoShown = false;

        function installable() { return isIos || !!window.ksInstallPrompt; }
        function showInstall() { button.hidden = false; }
        function hideInstall() { button.hidden = true; }

        // Sheet with the install choice. Only a tap may call prompt(), so the Install button calls it directly.
        function openInstallSheet() {
            var body = "<p>" + esc(t("installWhy")) + "</p>";
            if (isIos) body += "<p>" + esc(t("installIosSteps")) + "</p>";
            body += '<div class="dialog-foot"><button class="btn" type="button" data-install-later>' + esc(t("notNow")) + "</button>";
            if (!isIos) body += '<button class="btn btn-primary" type="button" data-install-now>' + esc(t("install")) + "</button>";
            body += "</div>";
            openSheet(t("installTitle"), body);
            $("[data-install-later]", el.sheet).addEventListener("click", function () { dismissInstall(); closeSheet(); });
            var now = $("[data-install-now]", el.sheet);
            if (now) now.addEventListener("click", function () {
                var prompt = window.ksInstallPrompt;
                closeSheet();
                if (!prompt) return;
                prompt.prompt();
                prompt.userChoice.then(function () { window.ksInstallPrompt = null; hideInstall(); }, function () { /* ignore */ });
            });
        }

        // Open the sheet once per browser session, when nothing else is open.
        function autoOpen() {
            if (autoShown || !installable() || installDismissed() || el.sheet.open) return;
            autoShown = true;
            openInstallSheet();
        }

        if (installable()) showInstall();
        button.addEventListener("click", function () { if (installable()) openInstallSheet(); });
        window.addEventListener("ks-installable", function () { showInstall(); autoOpen(); });
        window.addEventListener("appinstalled", function () {
            hideInstall();
            window.ksInstallPrompt = null;
            toast(t("installDone"));
        });
        autoOpen();
    }

    function init() {
        el = { jobs: $("#op-jobs"), banner: $("#op-banner"), bannerText: $("#op-banner-text"), sync: $("#op-sync"), stale: $("#op-stale"),
            attention: $("#op-attention"), sheet: $("#op-sheet"), toasts: $("#op-toasts"), lang: $("#op-lang") };
        applyStaticText();

        document.querySelector(".op-tabs").addEventListener("click", function (event) {
            var tab = event.target.closest("[role=tab]");
            if (!tab) return;
            state.scope = tab.dataset.scope;
            loadJobs();
        });
        el.jobs.addEventListener("click", function (event) {
            var button = event.target.closest("[data-act]");
            if (!button) return;
            var job = jobByAid(Number(button.closest(".op-job").dataset.aid));
            if (!job) return;
            var act = button.dataset.act;
            if (act === "start") openStart(job);
            else if (act === "complete") openComplete(job);
            else if (act === "location") shareLocation(job);
            else if (act === "diesel") openDiesel(job);
            else if (act === "confirm") openFarmerConfirm(job);
        });
        el.attention.addEventListener("click", async function (event) {
            var button = event.target.closest("[data-fix]");
            if (!button) return;
            var seq = Number(button.closest(".op-fail").dataset.seq);
            if (button.dataset.fix === "discard") await KSQueue.remove(seq);
            else await KSQueue.patch(seq, { status: "pending", error: "" });
            await refreshQueue(); render();
            if (button.dataset.fix === "retry") sync();
        });
        el.sheet.addEventListener("click", function (event) { if (event.target.closest("[data-close]")) closeSheet(); });
        el.sheet.addEventListener("close", function () { if (sheetCleanup) { sheetCleanup(); sheetCleanup = null; } });
        $("#op-diesel").addEventListener("click", function () { openDiesel(null); });
        $("#op-breakdown").addEventListener("click", openBreakdown);
        el.sync.addEventListener("click", function () { sync(); });
        el.lang.addEventListener("click", function () {
            lang = lang === "en" ? "hi" : "en";
            try { localStorage.setItem("ks.lang", lang); } catch (e) { /* storage blocked */ }
            applyStaticText(); render();
        });
        $("#op-logout").addEventListener("submit", logOut);
        window.addEventListener("online", function () { state.online = true; renderBanner(); sync().then(loadJobs); });
        window.addEventListener("offline", function () { state.online = false; renderBanner(); });
        document.addEventListener("visibilitychange", function () { if (!document.hidden && state.queue.length) sync(); });
        setInterval(function () { if (state.queue.some(function (a) { return a.status === "pending"; }) && navigator.onLine !== false) sync(); }, 30000);

        if ("serviceWorker" in navigator) navigator.serviceWorker.register("/operator/sw.js", { scope: "/operator/" }).catch(function () { /* needs https or localhost */ });
        setupInstall();

        el.jobs.innerHTML = '<p class="op-empty">' + esc(t("loading")) + "</p>";
        refreshQueue().then(function () { render(); return loadJobs(); }).then(loadMachines).then(function () { return sync(true); });
    }

    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init); else init();
})();
