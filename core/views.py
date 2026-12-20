from datetime import timedelta
from decimal import Decimal

from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe

from billing.models import Bill
from bookings.missed_calls import booking_url_for_farmer
from bookings.replan import affected_bookings
from billing.queries import UNPAID, with_balances
from config.page_views import list_page
from core.roles import is_owner, staff_required
from notifications.messages import normalize_phone, whatsapp_url
from notifications.models import NotificationLog
from notifications.presentation import HANDOFF_PREFIX
from notifications.service import message_label
from operations.diesel_check import check_machine, fill_reason
from operations.forms import BreakdownForm, DieselFillForm, MarkFixedForm, ServiceForm
from .forms import FarmerFilters, FarmerForm, MachineFilters, MachineForm
from .machine_status import machine_row
from .models import Farmer, Machine, MachineType


@staff_required
@require_safe
def machines(request):
    filters = MachineFilters(request.GET, label_suffix="")
    filters.is_valid()
    machines = Machine.objects.select_related("machine_type")
    if kind := filters.cleaned_data.get("machine_type"):
        machines = machines.filter(machine_type=kind)
    rows = [machine_row(machine) for machine in machines]
    if status := filters.cleaned_data.get("status"):
        rows = [row for row in rows if row["status"] == status]
    return list_page(request, "core/machines", rows, filters, heading="Machines",
                     introduction="Check what’s ready to work and what needs service.",
                     action_url=reverse("core:machine-new"), action_label="Add a machine",
                     empty_message="No machines match these filters." if request.GET else "No machines yet.")


@staff_required
@require_http_methods(["GET", "POST"])
def machine_edit(request, pk=None):
    machine = get_object_or_404(Machine, pk=pk) if pk is not None else Machine()
    form = MachineForm(request.POST if request.method == "POST" else None, instance=machine)
    if form.is_valid():
        machine = form.save()
        messages.success(request, f"Machine saved for {machine}.")
        return redirect("core:machine-detail", pk=machine.pk)
    has_types = MachineType.objects.exists()
    owner_user = is_owner(request.user)
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Edit machine" if pk else "Add a machine",
        "introduction": "Enter the machine details and current meter reading.", "save_label": "Save machine",
        "cancel_url": reverse("core:machine-detail", args=[pk]) if pk else reverse("core:machines"),
        "unavailable": "" if has_types else (
            "Add a machine type in Settings before adding a machine." if owner_user
            else "Ask the owner to add a machine type in Settings before adding a machine."
        ),
        "setup_url": reverse("settings:machine-type-new") if owner_user else "",
        "setup_label": "Add a machine type in Settings" if owner_user else "",
    })


@staff_required
@require_safe
def machine_detail(request, pk):
    machine = get_object_or_404(Machine.objects.select_related("machine_type"), pk=pk)
    out_of_action = machine.status == Machine.Status.BROKEN or machine.breakdown_set.filter(resolved_at__isnull=True).exists()
    now = timezone.now()
    fills = machine.dieselfill_set.select_related("job", "machine__machine_type")[:10]
    return render(request, "core/machine_detail.html", {
        "machine": machine, "row": machine_row(machine),
        "assignments": machine.assignment_set.select_related("booking__farmer", "operator").order_by("-slot", "-pk")[:10],
        "services": machine.servicelog_set.all()[:10], "breakdowns": machine.breakdown_set.all()[:10],
        "diesel": [(fill, fill_reason(fill)) for fill in fills],
        "diesel_check": check_machine(machine, now - timedelta(days=7), now),
        "can_fix": out_of_action,
        "replan_count": len(affected_bookings(machine)) if out_of_action else 0,
        "service_form": ServiceForm(initial={"done_on": timezone.localdate(), "engine_hours_at_service": machine.engine_hours}),
        "breakdown_form": BreakdownForm(),
        "mark_fixed_form": MarkFixedForm(),
        "diesel_form": DieselFillForm(machine=machine),
    })


@staff_required
@require_safe
def farmers(request):
    filters = FarmerFilters(request.GET, label_suffix="")
    filters.is_valid()
    bills = with_balances(Bill.objects.filter(farmer_id=OuterRef("pk"), status__in=UNPAID))
    bills = bills.filter(outstanding__gt=0).order_by().values("farmer_id")
    # Roll up each bill's independent line and payment sums by farmer.
    owed = bills.annotate(owed=Sum("outstanding")).values("owed")
    farmers = Farmer.objects.select_related("village").annotate(
        owed=Coalesce(Subquery(owed, output_field=DecimalField()), Decimal("0.00")),
    )
    if term := filters.cleaned_data.get("q"):
        farmers = farmers.filter(Q(name__icontains=term) | Q(phone__icontains=term))
    if village := filters.cleaned_data.get("village"):
        farmers = farmers.filter(village=village)
    return list_page(request, "core/farmers", farmers, filters, heading="Farmers",
                     action_url=reverse("core:farmer-new"), action_label="Add a farmer",
                     empty_message="No farmers match these filters." if request.GET else "No farmers yet.")


@staff_required
@require_http_methods(["GET", "POST"])
def farmer_edit(request, pk=None):
    farmer = get_object_or_404(Farmer, pk=pk) if pk is not None else Farmer()
    missed_call = request.GET.get("missed_call", "")
    initial = {"phone": request.GET.get("phone", "")} if pk is None else None
    form = FarmerForm(request.POST if request.method == "POST" else None, instance=farmer, initial=initial)
    if form.is_valid():
        try:
            with transaction.atomic():
                farmer = form.save()
        except IntegrityError as error:
            if not Farmer.objects.filter(phone=form.cleaned_data["phone"]).exclude(pk=pk).exists():
                raise error
            form.add_error("phone", "A farmer already uses this phone number.")
        else:
            messages.success(request, f"Farmer saved for {farmer}.")
            if missed_call.isdigit() and pk is None:
                return redirect(booking_url_for_farmer(farmer, missed_call))
            return redirect("core:farmer-detail", pk=farmer.pk)
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Edit farmer" if pk else "Add a farmer",
        "introduction": "Enter the farmer’s contact details and village.", "save_label": "Save farmer",
        "cancel_url": reverse("core:farmer-detail", args=[pk]) if pk else reverse("core:farmers"),
        "missed_call": missed_call,
    })


@staff_required
@require_safe
def farmer_detail(request, pk):
    farmer = get_object_or_404(Farmer.objects.select_related("village__district"), pk=pk)
    bills = list(with_balances(farmer.bill_set.all()))
    today = timezone.localdate()
    for bill in bills:
        bill.overdue = bill.status in UNPAID and bill.outstanding > 0 and bill.due_date < today
    history = farmer.notificationlog_set.all()[:10]
    fallback_log = None
    if normalize_phone(farmer.phone):
        fallback_log = next(
            (log for log in history if log.status in (NotificationLog.Status.NO_CHANNEL, NotificationLog.Status.FAILED)),
            None,
        )
    for log in history:
        log.label = message_label(log.template_key.removeprefix(HANDOFF_PREFIX))
    if fallback_log:
        key = fallback_log.template_key
        if key.startswith("bill_reminder:"):
            bill = next(
                (bill for bill in bills if key == f"bill_reminder:{bill.pk}" and bill.status in UNPAID and bill.outstanding > 0),
                None,
            )
            if bill:
                fallback_log.whatsapp_action = reverse("billing:remind-whatsapp", args=[bill.pk])
        elif key != "bill_reminder":
            fallback_log.whatsapp_action = reverse("core:message-whatsapp", args=[farmer.pk, fallback_log.pk])
    return render(request, "core/farmer_detail.html", {
        "farmer": farmer, "bills": bills,
        "owed": sum((bill.outstanding for bill in bills if bill.status in UNPAID and bill.outstanding > 0), Decimal(0)),
        "bookings": farmer.booking_set.select_related("machine_type").order_by("-created_at", "-pk"),
        "checkouts": farmer.toolcheckout_set.select_related("tool"),
        "message_history": history,
    })


@staff_required
@require_POST
def message_whatsapp(request, pk, log_pk):
    log = get_object_or_404(
        NotificationLog.objects.select_related("farmer").exclude(template_key__startswith="bill_reminder:"),
        pk=log_pk, farmer_id=pk, status__in=(NotificationLog.Status.NO_CHANNEL, NotificationLog.Status.FAILED),
    )
    url = whatsapp_url(log.farmer.phone, log.text)
    if not url:
        messages.warning(request, "Add a valid Indian mobile number before opening WhatsApp.")
        return redirect("core:farmer-detail", pk=pk)
    NotificationLog.objects.create(
        farmer=log.farmer, channel=NotificationLog.Channel.WHATSAPP,
        template_key=f"{HANDOFF_PREFIX}{log.template_key}", text=log.text,
        status=NotificationLog.Status.SENT, sent_at=timezone.now(),
    )
    return redirect(url)
