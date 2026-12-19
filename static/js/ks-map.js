// Village and machine map for the public queue and the schedule. Reads the JSON blob in #map-points.
// If Leaflet or the map tiles don't load, the list on the page still works and the notice stays visible.
(function () {
    var box = document.getElementById("ks-map");
    var blob = document.getElementById("map-points");
    if (!box || !blob || typeof L === "undefined") return;
    var data = JSON.parse(blob.textContent);
    var villages = data.villages || [];
    var machines = data.machines || [];
    if (!villages.length && !machines.length) {
        box.hidden = true;
        return;
    }
    var colours = { open: "#2F6B3A", waiting: "#C27803", neutral: "#6B7280" };
    var words = { open: "Open: 100 mm reached", waiting: "Waiting for rain", neutral: "No rain rule" };
    var map = L.map(box, { scrollWheelZoom: false });
    // OSM refuses tile requests with no Referer; the site-wide policy is same-origin, so send the origin for tiles only.
    var tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
        maxZoom: 18,
        referrerPolicy: "strict-origin-when-cross-origin",
        attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
    }).addTo(map);
    var notice = box.querySelector(".map-fallback");
    var failures = 0;
    tiles.on("tileload", function () { if (notice) { notice.remove(); notice = null; } });
    tiles.on("tileerror", function () { failures += 1; });
    var bounds = [];
    function text(tag, value, strong) {
        var el = document.createElement(tag);
        el.textContent = value;
        return el;
    }
    villages.forEach(function (v) {
        var marker = L.circleMarker([v.lat, v.lng], {
            radius: 10, color: colours[v.state], fillColor: colours[v.state], fillOpacity: 0.55, weight: 2
        }).addTo(map);
        var pop = document.createElement("div");
        pop.appendChild(text("strong", v.name));
        pop.appendChild(document.createElement("br"));
        if (v.mm !== null) pop.appendChild(text("span", v.mm + " of 100 mm"));
        if (v.mm !== null) pop.appendChild(document.createElement("br"));
        pop.appendChild(text("span", words[v.state]));
        pop.appendChild(document.createElement("br"));
        pop.appendChild(text("span", v.queued + " in the queue"));
        marker.bindPopup(pop);
        bounds.push([v.lat, v.lng]);
    });
    machines.forEach(function (m) {
        var marker = L.marker([m.lat, m.lng], { title: m.name }).addTo(map);
        var pop = document.createElement("div");
        pop.appendChild(text("strong", m.name));
        pop.appendChild(document.createElement("br"));
        pop.appendChild(text("span", m.status + " at " + m.village));
        marker.bindPopup(pop);
        bounds.push([m.lat, m.lng]);
    });
    if (bounds.length === 1) map.setView(bounds[0], 11);
    else map.fitBounds(bounds, { padding: [30, 30], maxZoom: 12 });
})();
