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


def role_context(request):
    return {"office_role": role_label(request.user)}
