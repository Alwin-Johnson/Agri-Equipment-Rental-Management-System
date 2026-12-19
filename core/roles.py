from functools import wraps

from django.contrib.auth.views import redirect_to_login
from django.shortcuts import render
from django.urls import reverse


def is_owner(user):
    return user.is_authenticated and (
        user.is_superuser or user.groups.filter(name="Owner").exists()
    )


def is_admin(user):
    return is_owner(user) or (
        user.is_authenticated and user.groups.filter(name="Admin").exists()
    )


def is_operator(user):
    """Operator-group logins use the operator portal, never the office pages."""
    return user.is_authenticated and user.is_active and user.groups.filter(name="Operator").exists()


def role_label(user):
    if is_owner(user):
        return "Owner"
    if user.is_authenticated and user.groups.filter(name="Admin").exists():
        return "Admin"
    return ""


def forbidden(request):
    return render(request, "403.html", status=403)


def require_role(check):
    def decorate(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not request.user.is_authenticated:
                return redirect_to_login(request.get_full_path(), reverse("login"))
            if not check(request.user):
                return forbidden(request)
            return view(request, *args, **kwargs)

        wrapped.role_check = check
        return wrapped

    return decorate


owner_required = require_role(is_owner)
staff_required = require_role(is_admin)


def all_records_allowed(user):
    return user.is_active and user.is_staff and is_owner(user)


NAV = (
    ("Business", "business", "M4 4v16h16M8 16v-4m5 4V8m5 8V5"),
    ("Today", "home", "M5 5h14a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V7a2 2 0 0 1 2-2zM16 3v4M8 3v4M3 10h18"),
    ("Bookings", "bookings:list", "M7 4h10a2 2 0 0 1 2 2v13a2 2 0 0 1-2 2H7a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2zM9 10h6m-6 4h6m-6 4h3"),
    ("Schedule", "schedule:board", "M3 5h18v16H3zM3 10h18M8 3v4m8-4v4M7 14h4m2 3h4"),
    ("Money", "billing:list", "M3 12a9 9 0 1 0 18 0a9 9 0 1 0-18 0M9 8h6m-6 3h6m-4-3c3 0 3 6-2 6l5 3"),
    ("Machines", "core:machines", "M3 17a4 4 0 1 0 8 0a4 4 0 1 0-8 0M16 18a3 3 0 1 0 6 0a3 3 0 1 0-6 0M7 13V5h6l2 7h5v3m-9 3h5"),
    ("Tools", "tools:list", "M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.5 2.5-2.4-.6-.6-2.4z"),
    ("Farmers", "core:farmers", "M6 8a3 3 0 1 0 6 0a3 3 0 1 0-6 0M3 20v-2a6 6 0 0 1 12 0v2m2-14a3 3 0 0 1 0 6m4 8v-2a5 5 0 0 0-3-4"),
    ("Settings", "settings:home", "M9 12a3 3 0 1 0 6 0a3 3 0 1 0-6 0M12 2v3m0 14v3M4.9 4.9 7 7m10 10 2.1 2.1M2 12h3m14 0h3M4.9 19.1 7 17M17 7l2.1-2.1"),
)
OWNER_ONLY = {"Business", "Settings"}


def current_section(match):
    if match is None:
        return ""
    namespace, name = match.namespace, match.url_name or ""
    if match.view_name == "business":
        return "Business"
    if match.view_name == "home":
        return "Today"
    if namespace == "core":
        return "Farmers" if name.startswith("farmer") or name.startswith("message") else "Machines"
    return {
        "bookings": "Bookings", "schedule": "Schedule", "billing": "Money",
        "operations": "Machines", "tools": "Tools", "settings": "Settings",
    }.get(namespace, "")


def role_context(request):
    role = role_label(request.user)
    if not role:
        return {"office_role": role}
    section = current_section(request.resolver_match)
    nav = [
        {"label": label, "url": reverse(url_name), "d": icon, "current": label == section}
        for label, url_name, icon in NAV if role == "Owner" or label not in OWNER_ONLY
    ]
    return {"office_role": role, "nav": nav, "nav_section": section}
