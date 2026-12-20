"""The operator web portal: an installable, offline-capable page over /operator/api/."""

import hashlib
import json
from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.contrib.staticfiles import finders
from django.http import Http404, HttpResponse
from django.shortcuts import render
from django.templatetags.static import static
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET

from core.models import Operator
from core.roles import forbidden, is_operator

# Everything the portal needs to open with no network (the page itself is cached by the worker).
PRECACHE_STATIC = (
    "css/app.css", "css/operator.css",
    "js/field-area.js", "js/offline-queue.js", "js/operator.js",
    "fonts/mukta-latin-400-normal.woff2", "fonts/mukta-latin-600-normal.woff2", "fonts/mukta-latin-800-normal.woff2",
    "fonts/mukta-devanagari-400-normal.woff2", "fonts/mukta-devanagari-600-normal.woff2",
    "fonts/mukta-devanagari-800-normal.woff2",
    "icons/operator-192.png", "icons/operator-512.png",
)


def operator_page(view):
    """Signed-in Operator-group logins only; everyone else gets sign-in or a 403."""

    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect_to_login(request.get_full_path(), reverse("login"))
        if not is_operator(request.user):
            return forbidden(request)
        return view(request, *args, **kwargs)

    return wrapped


@never_cache
@ensure_csrf_cookie
@operator_page
@require_GET
def portal(request):
    operator = Operator.objects.filter(user=request.user, is_active=True).first()
    return render(request, "operator/portal.html", {"operator": operator})


@require_GET
def manifest(request):
    data = {
        "name": "KhetSaathi Operator", "short_name": "KhetSaathi",
        "description": "Jobs, meter readings, diesel and breakdowns for Dharti Agri Rentals operators.",
        "start_url": reverse("operator:portal"), "scope": reverse("operator:portal"), "id": reverse("operator:portal"),
        "display": "standalone", "orientation": "portrait",
        "background_color": "#F7F5F0", "theme_color": "#2F6B3A",
        "icons": [
            {"src": static("icons/operator-192.png"), "sizes": "192x192", "type": "image/png", "purpose": "any maskable"},
            {"src": static("icons/operator-512.png"), "sizes": "512x512", "type": "image/png", "purpose": "any maskable"},
        ],
    }
    return HttpResponse(json.dumps(data), content_type="application/manifest+json")


@never_cache
@require_GET
def service_worker(request):
    """Served from /operator/ so its scope covers the portal; the source lives in static/js/operator-sw.js."""
    path = finders.find("js/operator-sw.js")
    if not path:
        raise Http404("Service worker source is missing.")
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    assets = [static(name) for name in PRECACHE_STATIC] + [reverse("operator:manifest")]
    # Hash the precached files too, so editing operator.js alone gives phones a new cache.
    digest = hashlib.sha256((source + json.dumps(assets)).encode())
    for name in PRECACHE_STATIC:
        found = finders.find(name)
        if found:
            with open(found, "rb") as handle:
                digest.update(handle.read())
    version = digest.hexdigest()[:12]
    header = (
        f"self.KS_VERSION = {json.dumps(version)};\n"
        f"self.KS_SHELL = {json.dumps(reverse('operator:portal'))};\n"
        f"self.KS_PRECACHE = {json.dumps(assets)};\n"
    )
    response = HttpResponse(header + source, content_type="application/javascript")
    response["Service-Worker-Allowed"] = reverse("operator:portal")
    return response
