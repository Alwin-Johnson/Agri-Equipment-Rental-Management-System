/* Field area from GPS points. Pure functions: no DOM, no network. */
(function (root) {
    "use strict";
    var EARTH_RADIUS_M = 6378137;      // WGS84 equatorial radius
    var SQ_M_PER_ACRE = 4046.8564224;

    function rad(deg) { return deg * Math.PI / 180; }

    /* Chamberlain-Duquette: area of a polygon on a sphere from its ring of {lat, lng} points (degrees).
       The ring closes itself. Returns square metres, always positive. */
    function ringAreaSquareMetres(points) {
        var n = points.length;
        if (n < 3) return 0;
        var total = 0;
        for (var i = 0; i < n; i++) {
            var a = points[i], b = points[(i + 1) % n];
            total += (rad(b.lng) - rad(a.lng)) * (2 + Math.sin(rad(a.lat)) + Math.sin(rad(b.lat)));
        }
        return Math.abs(total * EARTH_RADIUS_M * EARTH_RADIUS_M / 2);
    }

    /* Acres rounded to 2 dp, as a number, or null when there are fewer than 3 points. */
    function acresFromPoints(points) {
        if (points.length < 3) return null;
        return Math.round(ringAreaSquareMetres(points) / SQ_M_PER_ACRE * 100) / 100;
    }

    /* Ground distance in metres between two points (haversine), used to skip duplicate fixes. */
    function distanceMetres(a, b) {
        var dLat = rad(b.lat - a.lat), dLng = rad(b.lng - a.lng);
        var h = Math.sin(dLat / 2) * Math.sin(dLat / 2) + Math.cos(rad(a.lat)) * Math.cos(rad(b.lat)) * Math.sin(dLng / 2) * Math.sin(dLng / 2);
        return 2 * EARTH_RADIUS_M * Math.asin(Math.min(1, Math.sqrt(h)));
    }

    var api = { ringAreaSquareMetres: ringAreaSquareMetres, acresFromPoints: acresFromPoints, distanceMetres: distanceMetres, SQ_M_PER_ACRE: SQ_M_PER_ACRE };
    if (typeof module !== "undefined" && module.exports) module.exports = api;
    else root.KSArea = api;
})(typeof self !== "undefined" ? self : this);
