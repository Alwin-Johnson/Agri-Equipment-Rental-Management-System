from django.contrib.auth.forms import AuthenticationForm
from django.core.paginator import Paginator
from django.shortcuts import render
from django.utils.cache import patch_vary_headers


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
