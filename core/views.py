from decimal import Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.db.models import DecimalField, OuterRef, Q, Subquery, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_safe

from billing.models import Bill
from billing.queries import UNPAID, with_balances
from config.page_views import list_page
from .forms import FarmerFilters, FarmerForm, MachineFilters, MachineForm
from .machine_status import machine_row
from .models import Farmer, Machine, MachineType


@login_required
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


@login_required
@require_http_methods(["GET", "POST"])
def machine_edit(request, pk=None):
    machine = get_object_or_404(Machine, pk=pk) if pk is not None else Machine()
    form = MachineForm(request.POST if request.method == "POST" else None, instance=machine)
    if form.is_valid():
        machine = form.save()
        messages.success(request, f"Machine saved for {machine}.")
        return redirect("core:machine-detail", pk=machine.pk)
    has_types = MachineType.objects.exists()
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Edit machine" if pk else "Add a machine",
        "introduction": "Enter the machine details and current meter reading.", "save_label": "Save machine",
        "cancel_url": reverse("core:machine-detail", args=[pk]) if pk else reverse("core:machines"),
        "unavailable": "" if has_types else "Add a machine type in All records before adding a machine.",
        "setup_url": reverse("admin:core_machinetype_add"), "setup_label": "Add a machine type in All records",
    })


@login_required
@require_safe
def machine_detail(request, pk):
    machine = get_object_or_404(Machine.objects.select_related("machine_type"), pk=pk)
    return render(request, "core/machine_detail.html", {
        "machine": machine, "row": machine_row(machine),
        "assignments": machine.assignment_set.select_related("booking__farmer", "operator").order_by("-slot", "-pk")[:10],
        "services": machine.servicelog_set.all()[:10], "breakdowns": machine.breakdown_set.all()[:10],
        "diesel": machine.dieselfill_set.all()[:10],
        "can_fix": machine.status == Machine.Status.BROKEN or machine.breakdown_set.filter(resolved_at__isnull=True).exists(),
    })


@login_required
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
                     introduction="Find farmer contacts, bookings and unpaid bills.",
                     action_url=reverse("core:farmer-new"), action_label="Add a farmer",
                     empty_message="No farmers match these filters." if request.GET else "No farmers yet.")


@login_required
@require_http_methods(["GET", "POST"])
def farmer_edit(request, pk=None):
    farmer = get_object_or_404(Farmer, pk=pk) if pk is not None else Farmer()
    form = FarmerForm(request.POST if request.method == "POST" else None, instance=farmer)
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
            return redirect("core:farmer-detail", pk=farmer.pk)
    return render(request, "includes/edit_page.html", {
        "form": form, "heading": "Edit farmer" if pk else "Add a farmer",
        "introduction": "Enter the farmer’s contact details and village.", "save_label": "Save farmer",
        "cancel_url": reverse("core:farmer-detail", args=[pk]) if pk else reverse("core:farmers"),
    })


@login_required
@require_safe
def farmer_detail(request, pk):
    farmer = get_object_or_404(Farmer.objects.select_related("village__district"), pk=pk)
    bills = list(with_balances(farmer.bill_set.all()))
    return render(request, "core/farmer_detail.html", {
        "farmer": farmer, "bills": bills,
        "owed": sum((bill.outstanding for bill in bills if bill.status in UNPAID and bill.outstanding > 0), Decimal(0)),
        "bookings": farmer.booking_set.select_related("machine_type").order_by("-created_at", "-pk"),
        "checkouts": farmer.toolcheckout_set.select_related("tool"),
    })
