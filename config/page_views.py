from urllib.parse import unquote, urlsplit

from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django import forms
from django.core.paginator import Paginator
from django.utils.dateformat import format as format_date
from django.shortcuts import render
from django.urls import Resolver404, resolve, reverse
from django.utils.cache import patch_vary_headers


from core.roles import all_records_allowed, forbidden, is_admin, is_operator, is_owner


class StaffLoginForm(AuthenticationForm):
    error_messages = {
        "invalid_login": "Check your username and password and try again.",
        "inactive": "This account is inactive. Ask the owner for help.",
    }


def filter_pills(request, filters):
    """One removable pill per filter set in the URL, search excluded."""
    data = getattr(filters, "cleaned_data", {})
    pills = []
    for field in filters.visible_fields():
        value = data.get(field.name)
        if field.name == "q" or not request.GET.get(field.name) or value in (None, "", False):
            continue
        if isinstance(field.field, forms.BooleanField):
            text = field.label
        elif isinstance(field.field, forms.ModelChoiceField):
            text = f"{field.label}: {value}"
        elif isinstance(field.field, forms.ChoiceField):
            text = f"{field.label}: {dict(field.field.choices).get(value, value)}"
        elif isinstance(field.field, forms.DateField):
            text = f"{field.label}: {format_date(value, 'j M Y')}"
        else:
            text = f"{field.label}: {value}"
        query = request.GET.copy()
        query.pop(field.name, None)
        query.pop("page", None)
        pills.append({"text": text, "url": f"{request.path}?{query.urlencode()}" if query else request.path})
    return pills


def list_page(request, template, items, filters, **context):
    page = Paginator(items, 25).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    context.update(
        page=page, filters=filters, filter_query=query.urlencode(),
        has_filters=any(value.strip() for _, values in query.lists() for value in values),
        pills=filter_pills(request, filters),
    )
    partial = request.headers.get("HX-Request") == "true" and not request.headers.get("HX-History-Restore-Request")
    if partial:
        context["results_template"] = f"{template}_results.html"
    response = render(request, "includes/filter_results.html" if partial else f"{template}.html", context)
    patch_vary_headers(response, ["HX-Request", "HX-History-Restore-Request"])
    return response


class StaffLoginView(LoginView):
    authentication_form = StaffLoginForm

    def form_valid(self, form):
        response = super().form_valid(form)
        if not is_admin(self.request.user) and not is_operator(self.request.user):
            return forbidden(self.request)
        return response

    def get_success_url(self):
        target = self.get_redirect_url()
        if not is_admin(self.request.user) and is_operator(self.request.user):
            # Operators only ever land in their portal.
            if target and urlsplit(target).path.startswith("/operator/") and not target.startswith("/operator/api/"):
                return target
            return reverse("operator:portal")
        if target:
            try:
                match = resolve(unquote(urlsplit(target).path))
            except Resolver404:
                pass
            else:
                check = getattr(match.func, "role_check", None)
                if check and check(self.request.user):
                    return target
                if match.namespace == "admin" and all_records_allowed(self.request.user):
                    return target
        return reverse("business" if is_owner(self.request.user) else "home")
