from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from core.models import Machine
from core.roles import staff_required
from .forms import BreakdownForm, DieselFillForm, MarkFixedForm, RestockForm, ServiceForm, SparePartForm
from .models import SparePart, SparePartUsage
from .services import record_diesel_fill as record_diesel_fill_service, report_breakdown as report_breakdown_service
from .spare_services import add_spare_stock, use_spare_parts


@staff_required
@require_http_methods(["GET", "POST"])
def record_service(request, pk):
    with transaction.atomic():
        machines = Machine.objects.select_for_update() if request.method == "POST" else Machine.objects.all()
        machine = get_object_or_404(machines, pk=pk)
        form = ServiceForm(
            request.POST if request.method == "POST" else None,
            initial={"done_on": timezone.localdate(), "engine_hours_at_service": machine.engine_hours},
        )
        if form.is_valid():
            service = form.save(commit=False)
            if service.done_on > timezone.localdate():
                form.add_error("done_on", "Service date cannot be in the future.")
            if service.engine_hours_at_service < machine.engine_hours:
                form.add_error("engine_hours_at_service", "Service reading cannot be below the current meter.")
            if not form.errors:
                service.machine = machine
                try:
                    # Parts and the service are saved together: a shortfall leaves no service behind.
                    with transaction.atomic():
                        service.save()
                        machine.last_service_engine_hours = service.engine_hours_at_service
                        machine.engine_hours = service.engine_hours_at_service
                        if machine.status == Machine.Status.IN_SERVICE:
                            machine.status = Machine.Status.AVAILABLE
                        machine.save(update_fields=["last_service_engine_hours", "engine_hours", "status"])
                        use_spare_parts(machine=machine, usage=form.spare_usage(), service_log=service)
                except ValidationError as exc:
                    form.add_error(None, exc.messages)
                else:
                    messages.success(request, f"Service recorded for {machine}.")
                    return redirect("core:machine-detail", pk=pk)
    return render(request, "operations/log_form.html", {
        "form": form, "heading": "Record service", "machine": machine,
        "save_label": "Save service", "cancel_url": reverse("core:machine-detail", args=[pk]),
    })


@staff_required
@require_http_methods(["GET", "POST"])
def report_breakdown(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    form = BreakdownForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        try:
            report_breakdown_service(machine, form.cleaned_data["description"])
        except ValidationError as exc:
            form.add_error("description", exc.messages)
        else:
            messages.success(request, f"Breakdown reported for {machine}.")
            return redirect("core:machine-detail", pk=pk)
    return render(request, "operations/log_form.html", {
        "form": form, "heading": "Report breakdown", "machine": machine,
        "save_label": "Save breakdown", "cancel_url": reverse("core:machine-detail", args=[pk]),
    })


@staff_required
@require_POST
def mark_fixed(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    form = MarkFixedForm(request.POST)
    if form.is_valid():
        try:
            with transaction.atomic():
                machine = Machine.objects.select_for_update().get(pk=pk)
                open_breakdowns = machine.breakdown_set.filter(resolved_at__isnull=True)
                latest_open = open_breakdowns.order_by("-reported_at", "-pk").first()
                usage = form.spare_usage()
                if usage and latest_open is None:
                    raise ValidationError("There is no open breakdown to record spare parts against.")
                resolved = open_breakdowns.update(resolved_at=timezone.now())
                if resolved or machine.status == Machine.Status.BROKEN:
                    machine.status = Machine.Status.AVAILABLE
                    machine.save(update_fields=["status"])
                use_spare_parts(machine=machine, usage=usage, breakdown=latest_open)
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(request, f"{machine} marked fixed.")
            return redirect("core:machine-detail", pk=pk)
    return render(request, "operations/log_form.html", {
        "form": form, "heading": "Mark fixed", "machine": machine,
        "save_label": "Mark fixed", "cancel_url": reverse("core:machine-detail", args=[pk]),
    })


@staff_required
@require_http_methods(["GET", "POST"])
def diesel_fill(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    form = DieselFillForm(request.POST if request.method == "POST" else None, machine=machine)
    if request.method == "POST" and form.is_valid():
        try:
            record_diesel_fill_service(
                machine=machine, litres=form.cleaned_data["litres"], cost=form.cleaned_data["cost"],
                filled_at=form.cleaned_data["filled_at"], job=form.cleaned_data["job"],
            )
        except ValidationError as exc:
            form.add_error(None, exc.messages)
        else:
            messages.success(request, f"Diesel fill recorded for {machine}.")
            return redirect(reverse("core:machine-detail", args=[pk], fragment="diesel"))
    return render(request, "operations/log_form.html", {
        "form": form, "heading": "Record diesel fill", "machine": machine,
        "save_label": "Save diesel fill", "cancel_url": reverse("core:machine-detail", args=[pk]),
    })


@staff_required
@require_safe
def spares(request):
    parts = SparePart.objects.order_by("name", "pk")
    return render(request, "operations/spares.html", {
        "parts": parts, "low_count": parts.filter(stock_qty__lt=F("min_qty")).count(),
        "usages": SparePartUsage.objects.select_related("spare_part", "machine")[:15],
    })


@staff_required
@require_http_methods(["GET", "POST"])
def spare_edit(request, pk=None):
    part = get_object_or_404(SparePart, pk=pk) if pk is not None else SparePart()
    form = SparePartForm(request.POST if request.method == "POST" else None, instance=part)
    if form.is_valid():
        part = form.save()
        messages.success(request, f"Spare part saved: {part}.")
        return redirect("operations:spares")
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Edit spare part" if pk else "Add a spare part",
        "introduction": "Stock in hand changes when you restock or record parts used on a job.",
        "save_label": "Save spare part",
        "cancel_url": reverse("operations:spares"),
    })


@staff_required
@require_POST
def spare_restock(request, pk):
    part = get_object_or_404(SparePart, pk=pk)
    form = RestockForm(request.POST)
    if form.is_valid():
        try:
            add_spare_stock(part, form.cleaned_data["quantity"])
        except ValidationError as exc:
            messages.error(request, " ".join(exc.messages))
        else:
            messages.success(request, f"Added {form.cleaned_data['quantity']} to {part.name}.")
    else:
        messages.error(request, f"Enter a quantity of at least 1 for {part.name}.")
    return redirect("operations:spares")
