from django import forms
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_safe

from core.models import MachineType
from core.roles import staff_required
from .models import Booking
from .queue import OPEN_STATUSES
from .schedule_views import assignment_url
from .scheduler import next_in_queue, no_proposal_message, propose


class QueueFilters(forms.Form):
    machine_type = forms.ModelChoiceField(queryset=MachineType.objects.all(), empty_label="All machine types", required=False)


def prefilled_url(booking, proposal):
    """The booking page with the assign form prefilled. The person still confirms it through the normal assign POST."""
    return assignment_url(
        booking, proposal.machine, proposal.start, proposal.end,
        operator=proposal.operator.pk, travel_minutes=proposal.travel_minutes,
    )


@staff_required
@require_safe
def schedule_next(request):
    filters = QueueFilters(request.GET, label_suffix="")
    filters.is_valid()
    booking, proposal, skipped = next_in_queue(machine_type=filters.cleaned_data.get("machine_type"))
    return render(request, "bookings/schedule_next.html", {
        "filters": filters, "booking": booking, "proposal": proposal, "skipped": skipped,
        "use_url": prefilled_url(booking, proposal) if proposal else "",
        "no_slot": no_proposal_message(booking) if booking and proposal is None else "",
    })


@staff_required
@require_safe
def suggest_slot(request, pk):
    booking = get_object_or_404(Booking, pk=pk)
    if booking.status not in OPEN_STATUSES or booking.active_assignment:
        messages.error(request, "This booking is not open for scheduling.")
        return redirect("bookings:detail", pk=pk)
    proposal = propose(booking)
    if proposal is None:
        messages.error(request, no_proposal_message(booking))
        return redirect("bookings:detail", pk=pk)
    return redirect(prefilled_url(booking, proposal))
