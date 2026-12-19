from urllib.parse import unquote, urlsplit

from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.core.paginator import Paginator
from django.shortcuts import render
from django.urls import Resolver404, resolve, reverse
from django.utils.cache import patch_vary_headers


from core.roles import all_records_allowed, forbidden, is_admin, is_owner


class StaffLoginForm(AuthenticationForm):
    error_messages = {
        "invalid_login": "Check your username and password and try again.",
        "inactive": "This account is inactive. Ask the owner for help.",
    }


def list_page(request, template, items, filters, **context):
    page = Paginator(items, 25).get_page(request.GET.get("page"))
    query = request.GET.copy()
    query.pop("page", None)
    context.update(
        page=page, filters=filters, filter_query=query.urlencode(),
        has_filters=any(value.strip() for _, values in query.lists() for value in values),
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
        if not is_admin(self.request.user):
            return forbidden(self.request)
        return response

    def get_success_url(self):
        target = self.get_redirect_url()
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
