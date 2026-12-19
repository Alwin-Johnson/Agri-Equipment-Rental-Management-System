from django.contrib import messages
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from config.page_views import list_page
from core.models import District, Machine, MachineType, Operator, TelegramBookingLimits, Village
from core.roles import owner_required
from core.settings_forms import (
    STAFF_ROLE_NAMES,
    DistrictForm,
    MachineTypeForm,
    OperatorFilters,
    OperatorForm,
    StaffCreateForm,
    StaffEditForm,
    StaffFilters,
    StaffSetPasswordForm,
    TelegramBookingLimitsForm,
    VillageForm,
)


def _user_role_label(user):
    if user.is_superuser:
        return "Superuser"
    group_names = {group.name for group in user.groups.all()}
    for name in STAFF_ROLE_NAMES:
        if name in group_names:
            return name
    return "No role"


@owner_required
@require_safe
def settings_home(request):
    User = get_user_model()
    return render(request, "core/settings/home.html", {
        "machine_type_count": MachineType.objects.count(),
        "district_count": District.objects.count(),
        "village_count": Village.objects.count(),
        "active_operator_count": Operator.objects.filter(is_active=True).count(),
        "staff_count": User.objects.count(),
        "machine_count": Machine.objects.count(),
    })


@owner_required
@require_http_methods(["GET", "POST"])
def telegram_booking_limits(request):
    form = TelegramBookingLimitsForm(
        request.POST if request.method == "POST" else None, instance=TelegramBookingLimits.current(),
    )
    if form.is_valid():
        form.save()
        messages.success(request, "Telegram booking limits updated.")
        return redirect("settings:home")
    return render(request, "includes/edit_page.html", {
        "form": form,
        "heading": "Telegram booking limits",
        "save_label": "Save booking limits",
        "cancel_url": reverse("settings:home"),
    })


@owner_required
@require_safe
def machine_types(request):
    return render(request, "core/settings/machine_types.html", {
        "heading": "Machine types and rates",
        "action_url": reverse("settings:machine-type-new"),
        "action_label": "Add machine type",
        "machine_types": MachineType.objects.all(),
        "empty_message": "No machine types yet.",
    })


@owner_required
@require_http_methods(["GET", "POST"])
def machine_type_edit(request, pk=None):
    machine_type = get_object_or_404(MachineType, pk=pk) if pk is not None else MachineType()
    form = MachineTypeForm(request.POST if request.method == "POST" else None, instance=machine_type)
    if form.is_valid():
        machine_type = form.save()
        messages.success(
            request,
            f"Machine type updated for {machine_type}." if pk else f"Machine type added for {machine_type}.",
        )
        return redirect("settings:machine-types")
    return render(request, "includes/edit_page.html", {
        "form": form,
        "heading": "Edit machine type" if pk else "Add machine type",
        "save_label": "Save machine type",
        "cancel_url": reverse("settings:machine-types"),
    })


@owner_required
@require_safe
def places(request):
    districts = District.objects.prefetch_related(
        Prefetch("village_set", queryset=Village.objects.order_by("name", "pk")),
    )
    return render(request, "core/settings/places.html", {
        "heading": "Districts and villages",
        "action_url": reverse("settings:district-new"),
        "action_label": "Add district",
        "districts": districts,
        "empty_message": "No districts yet.",
    })


@owner_required
@require_http_methods(["GET", "POST"])
def district_edit(request, pk=None):
    district = get_object_or_404(District, pk=pk) if pk is not None else District()
    form = DistrictForm(request.POST if request.method == "POST" else None, instance=district)
    if form.is_valid():
        district = form.save()
        messages.success(
            request,
            f"District updated for {district}." if pk else f"District added for {district}.",
        )
        return redirect("settings:places")
    return render(request, "includes/edit_page.html", {
        "form": form,
        "heading": "Edit district" if pk else "Add district",
        "save_label": "Save district",
        "cancel_url": reverse("settings:places"),
    })


@owner_required
@require_http_methods(["GET", "POST"])
def village_edit(request, pk=None):
    village = get_object_or_404(Village, pk=pk) if pk is not None else Village()
    initial = None
    if pk is None and request.method == "GET" and (district_id := request.GET.get("district")):
        if District.objects.filter(pk=district_id).exists():
            initial = {"district": district_id}
    form = VillageForm(request.POST if request.method == "POST" else None, instance=village, initial=initial)
    if form.is_valid():
        try:
            with transaction.atomic():
                village = form.save()
        except IntegrityError as error:
            if not Village.objects.filter(
                name=form.cleaned_data["name"], district=form.cleaned_data["district"],
            ).exclude(pk=pk).exists():
                raise error
            form.add_error("name", "This village already exists in the selected district.")
        else:
            messages.success(
                request,
                f"Village updated for {village}." if pk else f"Village added for {village}.",
            )
            outside_indore = (
                (village.lat is not None and not (21 <= village.lat <= 24))
                or (village.lng is not None and not (74 <= village.lng <= 78))
            )
            if outside_indore:
                messages.info(request, "Note: coordinates are outside the Indore region (lat 21–24, lng 74–78).")
            return redirect("settings:places")
    return render(request, "includes/edit_page.html", {
        "form": form,
        "heading": "Edit village" if pk else "Add village",
        "save_label": "Save village",
        "cancel_url": reverse("settings:places"),
        "unavailable": "" if District.objects.exists() else "Add a district before adding a village.",
        "setup_url": reverse("settings:district-new"),
        "setup_label": "Add a district",
    })


@owner_required
@require_safe
def operators(request):
    filters = OperatorFilters(request.GET, label_suffix="")
    filters.is_valid()
    queryset = Operator.objects.select_related("user").prefetch_related("can_operate")
    if term := filters.cleaned_data.get("q"):
        queryset = queryset.filter(Q(name__icontains=term) | Q(phone__icontains=term))
    if status := filters.cleaned_data.get("status"):
        queryset = queryset.filter(is_active=(status == "active"))
    if machine_type := filters.cleaned_data.get("machine_type"):
        queryset = queryset.filter(can_operate=machine_type)
    return list_page(
        request, "core/settings/operators", queryset, filters,
        heading="Operators",
        action_url=reverse("settings:operator-new"),
        action_label="Add operator",
        empty_message="No operators match these filters." if Operator.objects.exists() else "No operators yet.",
    )


@owner_required
@require_http_methods(["GET", "POST"])
def operator_edit(request, pk=None):
    operator = get_object_or_404(Operator, pk=pk) if pk is not None else Operator()
    form = OperatorForm(request.POST if request.method == "POST" else None, instance=operator)
    if form.is_valid():
        try:
            with transaction.atomic():
                operator = form.save()
        except IntegrityError as error:
            if Operator.objects.filter(phone=form.cleaned_data["phone"]).exclude(pk=pk).exists():
                form.add_error("phone", "An operator already uses this phone number.")
            else:
                raise error
        else:
            messages.success(
                request,
                f"Operator updated for {operator}." if pk else f"Operator added for {operator}.",
            )
            return redirect("settings:operators")
    return render(request, "core/settings/operator_edit.html", {
        "form": form,
        "operator": operator if pk is not None else None,
        "heading": "Edit operator" if pk else "Add operator",
        "save_label": "Save operator",
        "cancel_url": reverse("settings:operators"),
    })


@owner_required
@require_safe
def staff_list(request):
    filters = StaffFilters(request.GET, label_suffix="")
    filters.is_valid()
    User = get_user_model()
    queryset = User.objects.prefetch_related("groups").order_by("username", "pk")
    if term := filters.cleaned_data.get("q"):
        queryset = queryset.filter(
            Q(username__icontains=term) | Q(first_name__icontains=term) | Q(last_name__icontains=term),
        )
    if role := filters.cleaned_data.get("role"):
        if role == "Superuser":
            queryset = queryset.filter(is_superuser=True)
        else:
            queryset = queryset.filter(is_superuser=False, groups__name=role)
    rows = [{"user": user, "role": _user_role_label(user)} for user in queryset]
    return list_page(
        request, "core/settings/staff", rows, filters,
        heading="Staff logins",
        action_url=reverse("settings:staff-new"),
        action_label="Add staff login",
        empty_message="No logins match these filters." if User.objects.exists() else "No staff logins yet.",
    )


@owner_required
@require_http_methods(["GET", "POST"])
def staff_create(request):
    form = StaffCreateForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        user = form.save()
        role = form.cleaned_data["role"]
        display_name = user.get_full_name() or user.username
        messages.success(request, f"Login created for {display_name} ({role}).")
        return redirect("settings:staff")
    return render(request, "includes/edit_page.html", {
        "form": form,
        "heading": "Add staff login",
        "save_label": "Create login",
        "cancel_url": reverse("settings:staff"),
    })


@owner_required
@require_http_methods(["GET", "POST"])
def staff_edit(request, pk):
    User = get_user_model()
    target_user = get_object_or_404(User.objects.prefetch_related("groups"), pk=pk)
    if target_user.is_superuser:
        if request.method == "POST":
            messages.warning(request, "Superusers are managed in raw records.")
        return render(request, "core/settings/staff_edit.html", {
            "target_user": target_user,
            "role_label": "Superuser",
            "is_superuser_readonly": True,
            "heading": target_user.get_full_name() or target_user.username,
            "cancel_url": reverse("settings:staff"),
        })

    is_password_post = request.method == "POST" and (
        request.POST.get("action") == "password"
        or ("new_password1" in request.POST and "role" not in request.POST)
    )
    if request.method == "POST" and is_password_post:
        form = StaffEditForm(instance=target_user, actor=request.user)
        password_form = StaffSetPasswordForm(target_user, request.POST)
        if password_form.is_valid():
            password_form.save()
            display_name = target_user.get_full_name() or target_user.username
            messages.success(request, f"Password updated for {display_name}.")
            return redirect("settings:staff-edit", pk=target_user.pk)
    else:
        form = StaffEditForm(
            request.POST if request.method == "POST" else None,
            instance=target_user,
            actor=request.user,
        )
        password_form = StaffSetPasswordForm(target_user)
        if request.method == "POST" and form.is_valid():
            target_user = form.save()
            role = form.cleaned_data["role"]
            display_name = target_user.get_full_name() or target_user.username
            messages.success(request, f"Login updated for {display_name} ({role}).")
            return redirect("settings:staff")

    return render(request, "core/settings/staff_edit.html", {
        "target_user": target_user,
        "role_label": _user_role_label(target_user),
        "is_superuser_readonly": False,
        "form": form,
        "password_form": password_form,
        "heading": f"Edit {target_user.get_full_name() or target_user.username}",
        "save_label": "Save login",
        "cancel_url": reverse("settings:staff"),
    })
