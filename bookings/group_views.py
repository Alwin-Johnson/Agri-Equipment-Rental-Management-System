from datetime import timedelta

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.db.models import Q
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from core.roles import is_owner, staff_required
from .forms import AddMemberForm, AssignGroupForm, GroupForm
from .groups import OPEN_BOOKING_STATUSES, add_member_booking, assign_group, group_bookings, group_summary
from .models import BookingGroup
from .rain import rain_totals, rain_waiting
from .scheduling import CLOSE_HOUR, OPEN_HOUR


@staff_required
@require_safe
def group_list(request):
    groups = BookingGroup.objects.select_related("sarpanch", "village", "machine_type")
    rows = [(group, group_summary(group)) for group in groups]
    return render(request, "bookings/groups.html", {"rows": rows})


@staff_required
@require_http_methods(["GET", "POST"])
def group_edit(request, pk=None):
    group = get_object_or_404(BookingGroup, pk=pk) if pk is not None else BookingGroup()
    # Admins see agreed_rate disabled; GroupForm keeps the stored value and ignores anything posted.
    can_set_rate = is_owner(request.user)
    if request.method == "POST":
        form = GroupForm(request.POST, instance=group, can_set_rate=can_set_rate)
        if form.is_valid():
            group = form.save()
            messages.success(request, f"Group saved: {group}.")
            return redirect("bookings:group-detail", pk=group.pk)
    else:
        form = GroupForm(instance=group, can_set_rate=can_set_rate)
    return render(request, "bookings/group_form.html", {
        "form": form, "heading": "Edit group" if pk is not None else "New group",
        "save_label": "Save group",
        "cancel_url": reverse("bookings:group-detail", args=[pk]) if pk is not None else reverse("bookings:group-list"),
        "can_set_rate": can_set_rate,
    })


def member_initial(group):
    today = timezone.localdate()
    last = group_bookings(group).order_by("-pk").first()
    if last:
        dates = {"preferred_from": last.preferred_from, "preferred_to": last.preferred_to}
    else:
        dates = {"preferred_from": today, "preferred_to": today + timedelta(days=3)}
    return {
        "village": group.village_id,
        "machine_type": group.machine_type_id or (last.machine_type_id if last else None),
        "area_unit": "ACRE",
        **dates,
    }


def open_rain_waiting(group):
    return rain_waiting(list(group_bookings(group).filter(status__in=OPEN_BOOKING_STATUSES).filter(~Q(assignments__is_active=True))))


def render_group_detail(request, group, member_form=None, assign_form=None):
    if member_form is None:
        member_form = AddMemberForm(initial=member_initial(group))
    if assign_form is None:
        assign_form = AssignGroupForm(group=group, rain_waiting=bool(open_rain_waiting(group)))
    summary = group_summary(group)
    return render(request, "bookings/group_detail.html", {
        "group": group, "summary": summary,
        "rain_by_village": rain_totals(list({booking.village_id for booking, _ in summary["members"]})),
        "member_form": member_form, "assign_form": assign_form,
        "open_hour": OPEN_HOUR, "close_hour": CLOSE_HOUR,
    })


@staff_required
@require_safe
def group_detail(request, pk):
    return render_group_detail(request, get_object_or_404(BookingGroup, pk=pk))


@staff_required
@require_POST
def group_add_member(request, pk):
    group = get_object_or_404(BookingGroup, pk=pk)
    form = AddMemberForm(request.POST)
    if form.is_valid():
        data = form.cleaned_data
        try:
            booking = add_member_booking(
                group, farmer=data["farmer"], area_value=data["area_value"], area_unit=data["area_unit"],
                preferred_from=data["preferred_from"], preferred_to=data["preferred_to"],
                village=data["village"], machine_type=data["machine_type"], notes=data["notes"],
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, f"Booking {booking.pk} added for {booking.farmer}.")
            return redirect("bookings:group-detail", pk=pk)
    return render_group_detail(request, group, member_form=form)


@staff_required
@require_POST
def group_assign(request, pk):
    group = get_object_or_404(BookingGroup, pk=pk)
    form = AssignGroupForm(request.POST, group=group, rain_waiting=bool(open_rain_waiting(group)))
    if form.is_valid():
        data = form.cleaned_data
        try:
            assignments = assign_group(
                group, machine=data["machine"], operator=data["operator"],
                start=data["start"], travel_minutes=data["travel_minutes"],
                rain_override_by=request.user.get_username() if data.get("rain_override") else None,
                companion_machine=data.get("companion_machine"),
            )
        except ValidationError as error:
            form.add_error(None, error)
        else:
            messages.success(request, f"{len(assignments)} bookings scheduled on {data['machine']} with {data['operator']}.")
            return redirect("bookings:group-detail", pk=pk)
    return render_group_detail(request, group, assign_form=form)
