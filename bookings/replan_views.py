from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_http_methods

from core.models import Machine
from core.roles import staff_required
from operations.models import Breakdown
from .replan import ReplanChoice, apply_replan, preview_replan


def machine_is_out(machine):
    return machine.status == Machine.Status.BROKEN or Breakdown.objects.filter(machine=machine, resolved_at__isnull=True).exists()


def int_or_none(value):
    value = (value or "").strip()
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 18 else None


def posted_choices(post):
    """The ticked rows of the preview form. A row without a machine goes back to the queue."""
    choices = []
    for raw_id in post.getlist("apply"):
        booking_id = int_or_none(raw_id)
        if booking_id is None:
            continue
        machine_id = int_or_none(post.get(f"machine_{raw_id}"))
        choice = ReplanChoice(booking_id=booking_id)
        if machine_id is not None:
            choice.machine_id = machine_id
            choice.companion_machine_id = int_or_none(post.get(f"companion_{raw_id}"))
            choice.operator_id = int_or_none(post.get(f"operator_{raw_id}"))
            choice.start = parse_datetime(post.get(f"start_{raw_id}", ""))
            choice.end = parse_datetime(post.get(f"end_{raw_id}", ""))
            choice.travel_minutes = int_or_none(post.get(f"travel_{raw_id}")) or 0
            if None in (choice.operator_id, choice.start, choice.end) or choice.end <= choice.start:
                continue
        choices.append(choice)
    return choices


@staff_required
@require_http_methods(["GET", "POST"])
def machine_replan(request, pk):
    machine = get_object_or_404(Machine.objects.select_related("machine_type"), pk=pk)
    if not machine_is_out(machine):
        messages.error(request, f"{machine} has no open breakdown, so there is nothing to re-plan.")
        return redirect("core:machine-detail", pk=pk)
    if request.method == "POST":
        choices = posted_choices(request.POST)
        if not choices:
            messages.error(request, "Tick at least one booking to re-plan.")
            return redirect("bookings:machine-replan", pk=pk)
        results = apply_replan(machine, request.user, choices)
        return render(request, "bookings/machine_replan_result.html", {
            "machine": machine, "results": results,
            "counts": {kind: sum(1 for r in results if r.outcome == kind) for kind in ("moved", "queued", "failed", "skipped")},
        })
    return render(request, "bookings/machine_replan.html", {"machine": machine, "rows": preview_replan(machine)})
