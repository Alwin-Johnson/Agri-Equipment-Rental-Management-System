from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from core.models import Machine
from core.roles import staff_required
from .forms import BreakdownForm, ServiceForm
from .services import report_breakdown as report_breakdown_service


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
                service.save()
                machine.last_service_engine_hours = service.engine_hours_at_service
                machine.engine_hours = service.engine_hours_at_service
                if machine.status == Machine.Status.IN_SERVICE:
                    machine.status = Machine.Status.AVAILABLE
                machine.save(update_fields=["last_service_engine_hours", "engine_hours", "status"])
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
    with transaction.atomic():
        machine = get_object_or_404(Machine.objects.select_for_update(), pk=pk)
        resolved = machine.breakdown_set.filter(resolved_at__isnull=True).update(resolved_at=timezone.now())
        if resolved or machine.status == Machine.Status.BROKEN:
            machine.status = Machine.Status.AVAILABLE
            machine.save(update_fields=["status"])
            messages.success(request, f"{machine} marked fixed.")
    return redirect("core:machine-detail", pk=pk)
