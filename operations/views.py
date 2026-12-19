from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST

from core.models import Machine
from .forms import BreakdownForm, ServiceForm


@login_required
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
            service.machine = machine
            service.save()
            machine.last_service_engine_hours = service.engine_hours_at_service
            machine.engine_hours = max(machine.engine_hours, service.engine_hours_at_service)
            if machine.status == Machine.Status.IN_SERVICE:
                machine.status = Machine.Status.AVAILABLE
            machine.save(update_fields=["last_service_engine_hours", "engine_hours", "status"])
            messages.success(request, f"Service recorded for {machine}.")
            return redirect("core:machine-detail", pk=pk)
    return render(request, "operations/log_form.html", {
        "form": form, "heading": "Record service", "introduction": f"Enter the service details for {machine}.",
        "save_label": "Save service", "cancel_url": reverse("core:machine-detail", args=[pk]),
    })


@login_required
@require_http_methods(["GET", "POST"])
def report_breakdown(request, pk):
    machine = get_object_or_404(Machine, pk=pk)
    form = BreakdownForm(request.POST if request.method == "POST" else None)
    if form.is_valid():
        with transaction.atomic():
            machine = get_object_or_404(Machine.objects.select_for_update(), pk=pk)
            breakdown = form.save(commit=False)
            breakdown.machine = machine
            breakdown.save()
            machine.status = Machine.Status.BROKEN
            machine.save(update_fields=["status"])
        messages.success(request, f"Breakdown reported for {machine}.")
        return redirect("core:machine-detail", pk=pk)
    return render(request, "operations/log_form.html", {
        "form": form, "heading": "Report breakdown", "introduction": f"Describe what went wrong with {machine}.",
        "save_label": "Save breakdown", "cancel_url": reverse("core:machine-detail", args=[pk]),
    })


@login_required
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
