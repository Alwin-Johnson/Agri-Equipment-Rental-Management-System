"""Session-authenticated JSON endpoints for the operator portal."""

import json
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from functools import wraps

from django.contrib.auth import authenticate, login as auth_login, logout as auth_logout
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.backends.postgresql.psycopg_any import DateTimeTZRange
from django.http import JsonResponse
from django.middleware.csrf import get_token
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from django.views.decorators.http import require_GET, require_POST

from ai.ai import AIUnavailable, read_hour_meter
from billing.services import get_bill_for_job
from bookings.models import Assignment, Booking
from core.models import Farmer, Machine, Operator
from core.phones import matching_mobile_numbers, normalize_indian_phone
from notifications.reminders import send_overdue_tool_reminder
from .models import Breakdown, DieselFill, Job, Tool, ToolCheckout
from .services import (
    FarmerAlreadyAnswered, complete_job, notify_completed_job, record_diesel_fill, record_farmer_confirmation,
    report_breakdown, set_job_location, start_job,
)
from .tool_services import active_checkouts, available_tools, checkout_tool, overdue_checkouts, return_preview, return_tool


def operator_required(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return error("Sign in required.", 401)
        if not request.user.is_active or not request.user.groups.filter(name="Operator").exists():
            return error("Operator access required.", 403)
        request.operator = Operator.objects.filter(user=request.user, is_active=True).first()
        if request.operator is None:
            return error("No active operator profile is linked to this login.", 403)
        try:
            return view(request, *args, **kwargs)
        except (ValueError, TypeError, InvalidOperation, ValidationError) as exc:
            detail = " ".join(exc.messages) if isinstance(exc, ValidationError) else "Invalid request data."
            return error(detail, 400)

    return wrapped


def error(message, status):
    return JsonResponse({"error": message}, status=status)


@ensure_csrf_cookie
@require_GET
def session(request):
    operator = Operator.objects.filter(user=request.user, is_active=True).first() if request.user.is_authenticated else None
    return JsonResponse({"authenticated": bool(operator and request.user.groups.filter(name="Operator").exists()),
                         "csrf_token": get_token(request)})


@require_POST
def login(request):
    data = payload(request)
    user = authenticate(request, username=required(data, "username"), password=required(data, "password"))
    if user is None:
        return error("Invalid credentials.", 401)
    operator = Operator.objects.filter(user=user, is_active=True).first()
    if operator is None or not user.groups.filter(name="Operator").exists():
        return error("No active operator profile is linked to this login.", 403)
    auth_login(request, user)
    return JsonResponse({"id": operator.pk, "name": operator.name})


@require_POST
def logout(request):
    auth_logout(request)
    return JsonResponse({"signed_out": True})


def payload(request):
    if request.content_type == "application/json":
        try:
            value = json.loads(request.body)
        except (ValueError, UnicodeError):
            raise ValidationError("Invalid JSON body.") from None
        if not isinstance(value, dict):
            raise ValidationError("A JSON object is required.")
        return value
    return request.POST


def required(data, key):
    value = data.get(key)
    if value is None or str(value).strip() == "":
        raise ValidationError(f"{key} is required.")
    return value


def confirmed(data):
    return data.get("confirm") in (True, "true")


def photo(request, key):
    upload = request.FILES.get(key)
    if upload is None:
        return None
    if upload.size > 10 * 1024 * 1024 or upload.content_type not in ("image/jpeg", "image/png"):
        raise ValidationError(f"{key} must be a JPEG or PNG image under 10 MB.")
    header = upload.read(8)
    upload.seek(0)
    if not (header.startswith(b"\xff\xd8\xff") or header == b"\x89PNG\r\n\x1a\n"):
        raise ValidationError(f"{key} is not a valid JPEG or PNG image.")
    return upload


def own_assignment(operator, pk):
    return Assignment.objects.filter(pk=pk, operator=operator, is_active=True).select_related(
        "booking__farmer", "booking__village", "machine", "operator"
    ).first()


def own_job(operator, pk):
    return Job.objects.filter(pk=pk, assignment__operator=operator, assignment__is_active=True).select_related(
        "assignment__booking__farmer", "assignment__booking__village", "assignment__machine"
    ).first()


def own_job_for_assignment(operator, assignment):
    return Job.objects.filter(assignment=assignment).select_related(
        "assignment__booking__farmer", "assignment__booking__village", "assignment__machine"
    ).first() if assignment.operator_id == operator.pk else None


def completion_data(job, bill, **extra):
    return {"job_id": job.pk, "status": "COMPLETED", "bill": {"number": bill.number, "total": str(bill.total)}, **extra}


def job_data(assignment):
    booking = assignment.booking
    job = getattr(assignment, "job", None)
    return {
        "assignment_id": assignment.pk, "job_id": job.pk if job else None,
        "booking_id": booking.pk, "status": booking.status,
        "machine": {"id": assignment.machine_id, "name": assignment.machine.name},
        "farmer": {"id": booking.farmer_id, "name": booking.farmer.name, "phone": booking.farmer.phone},
        "village": {"id": booking.village_id, "name": booking.village.name},
        "scheduled_start": assignment.slot.lower.isoformat(), "scheduled_end": assignment.slot.upper.isoformat(),
        "area_acres": str(booking.area_acres),
        "started_at": job.started_at.isoformat() if job and job.started_at else None,
        "ended_at": job.ended_at.isoformat() if job and job.ended_at else None,
        "start_meter": str(job.start_hour_meter) if job and job.start_hour_meter is not None else None,
        "end_meter": str(job.end_hour_meter) if job and job.end_hour_meter is not None else None,
        "acres_covered": str(job.acres_covered) if job and job.acres_covered is not None else None,
        "stoppage_minutes": job.stoppage_minutes if job else None,
        "latitude": str(job.lat) if job and job.lat is not None else None,
        "longitude": str(job.lng) if job and job.lng is not None else None,
        "notes": job.notes if job else "",
        "farmer_confirmation": job.farmer_confirmation if job else None,
        "confirmed_via": job.confirmed_via if job else "",
        "bill_total": str(bill.total) if job and (bill := get_bill_for_job(job)) else None,
    }


@operator_required
@require_GET
def profile(request):
    op = request.operator
    return JsonResponse({"id": op.pk, "name": op.name, "phone": op.phone})


@operator_required
@require_GET
def jobs(request):
    scope = request.GET.get("scope", "today")
    if scope not in ("today", "upcoming", "active", "completed"):
        return error("Invalid scope.", 400)
    now = timezone.now()
    tz = timezone.get_default_timezone()
    today = timezone.localdate(now, tz)
    start = datetime.combine(today, time.min, tzinfo=tz)
    end = start + timedelta(days=1)
    rows = Assignment.objects.filter(operator=request.operator, is_active=True).select_related(
        "booking__farmer", "booking__village", "machine"
    ).prefetch_related("job").order_by("slot", "pk")
    if scope == "today":
        rows = rows.filter(slot__overlap=DateTimeTZRange(start, end))
    elif scope == "upcoming":
        rows = rows.filter(slot__startswith__gte=end, booking__status=Booking.Status.SCHEDULED)
    elif scope == "active":
        rows = rows.filter(booking__status=Booking.Status.IN_PROGRESS)
    else:
        rows = rows.filter(booking__status=Booking.Status.COMPLETED)
    return JsonResponse({"jobs": [job_data(row) for row in rows]})


@operator_required
@require_GET
def job_detail(request, pk):
    job = own_job(request.operator, pk)
    if job is None:
        return error("Job not found.", 404)
    return JsonResponse(job_data(job.assignment))


@operator_required
@require_POST
def meter_read(request):
    upload = photo(request, "photo")
    if upload is None or upload.content_type != "image/jpeg":
        return error("A JPEG meter photo is required.", 400)
    try:
        reading = read_hour_meter(upload.read())
    except AIUnavailable:
        return error("Could not read the meter. Enter the reading manually.", 422)
    return JsonResponse({"reading": str(reading) if reading is not None else None})


@operator_required
@require_POST
def start(request, pk):
    assignment = own_assignment(request.operator, pk)
    if assignment is None:
        return error("Assignment not found.", 404)
    data = payload(request)
    reading = required(data, "reading")
    upload = photo(request, "photo")
    lat, lng = data.get("latitude"), data.get("longitude")
    if (lat is None) != (lng is None):
        return error("Provide both latitude and longitude.", 400)
    if not confirmed(data):
        return JsonResponse({"preview": {"assignment_id": pk, "reading": str(reading), "has_photo": bool(upload), "latitude": lat, "longitude": lng}})
    # A queued start can reach the server twice (a reply lost on a bad connection): answer with the job
    # that already exists instead of failing or writing a second reading.
    replay = own_job_for_assignment(request.operator, assignment)
    if replay is not None:
        return JsonResponse({"job": job_data(replay.assignment), "replayed": True})
    try:
        with transaction.atomic():
            job = start_job(assignment, reading, photo=upload)
            if lat is not None:
                set_job_location(job, lat, lng)
    except ValidationError:
        replay = own_job_for_assignment(request.operator, assignment)
        if replay is None:
            raise
        return JsonResponse({"job": job_data(replay.assignment), "replayed": True})
    return JsonResponse({"job": job_data(own_job(request.operator, job.pk).assignment)}, status=201)


@operator_required
@require_POST
def complete(request, pk):
    job = own_job(request.operator, pk)
    if job is None:
        return error("Job not found.", 404)
    data = payload(request)
    reading = required(data, "end_reading")
    acres = required(data, "acres")
    end_photo = photo(request, "end_photo")
    field_photo = photo(request, "field_photo")
    stoppage = int(data.get("stoppage_minutes") or 0)
    lat, lng = data.get("latitude"), data.get("longitude")
    if (lat in (None, "")) != (lng in (None, "")):
        return error("Provide both latitude and longitude.", 400)
    if not confirmed(data):
        return JsonResponse({"preview": {"job_id": pk, "end_reading": str(reading), "acres": str(acres), "stoppage_minutes": stoppage, "has_end_photo": bool(end_photo), "has_field_photo": bool(field_photo)}})
    # A replayed complete (queued offline, reply lost) answers with the bill already issued.
    bill = completed_bill(job)
    if bill is not None:
        return JsonResponse(completion_data(job, bill, replayed=True))
    try:
        with transaction.atomic():
            if lat not in (None, "") and job.lat is None:
                # The start position wins; this only fills a job that was started without a fix.
                set_job_location(job, lat, lng)
            completed = complete_job(job, reading, acres, photo=end_photo, field_photo=field_photo, stoppage_minutes=stoppage)
            bill = get_bill_for_job(completed)
            if bill is None:
                raise ValidationError("The completed job has no bill.")
            transaction.on_commit(lambda: notify_completed_job(completed, bill))
    except ValidationError:
        job = own_job(request.operator, pk)
        bill = completed_bill(job) if job is not None else None
        if bill is None:
            raise
        return JsonResponse(completion_data(job, bill, replayed=True))
    return JsonResponse(completion_data(completed, bill, notification="attempted_after_commit"))


@operator_required
@require_POST
def farmer_confirm(request, pk):
    job = own_job(request.operator, pk)
    if job is None:
        return error("Job not found.", 404)
    data = payload(request)
    decision = required(data, "decision")
    if decision not in ("confirm", "dispute"):
        return error("decision must be confirm or dispute.", 400)
    target = Job.FarmerConfirmation.CONFIRMED if decision == "confirm" else Job.FarmerConfirmation.DISPUTED
    signature = photo(request, "signature")
    reason = str(data.get("reason") or "").strip()
    if target == Job.FarmerConfirmation.CONFIRMED and signature is None:
        return error("The farmer's signature (PNG or JPEG) is required to confirm.", 400)
    if target == Job.FarmerConfirmation.DISPUTED and not reason:
        return error("A reason is required when the farmer disagrees.", 400)
    if len(reason) > 500:
        return error("Reason is too long.", 400)
    if job.ended_at is None:
        return error("The job must be completed before the farmer confirms it.", 409)
    # Same answer sent twice (queued offline, reply lost): answer with the record, do not write again.
    if job.farmer_confirmation == target:
        return JsonResponse(farmer_confirm_data(job, replayed=True))
    try:
        job = record_farmer_confirmation(job, target, via=Job.ConfirmedVia.OPERATOR_PHONE, signature=signature, reason=reason)
    except FarmerAlreadyAnswered as exc:
        return error(f"The farmer has already answered this job: {exc.decision.lower()}. Nothing was changed.", 409)
    return JsonResponse(farmer_confirm_data(job), status=200)


def farmer_confirm_data(job, **extra):
    return {"job_id": job.pk, "farmer_confirmation": job.farmer_confirmation, "confirmed_via": job.confirmed_via,
            "confirmed_at": job.confirmed_at.isoformat() if job.confirmed_at else None, **extra}


def completed_bill(job):
    if job is None or job.ended_at is None:
        return None
    return get_bill_for_job(job)


@operator_required
@require_POST
def location(request, pk):
    job = own_job(request.operator, pk)
    if job is None:
        return error("Job not found.", 404)
    data = payload(request)
    saved = set_job_location(job, required(data, "latitude"), required(data, "longitude"))
    return JsonResponse({"job_id": pk, "latitude": str(saved.lat), "longitude": str(saved.lng)})


@operator_required
@require_GET
def machines(request):
    rows = Machine.objects.exclude(status=Machine.Status.RETIRED).order_by("name", "pk")
    return JsonResponse({"machines": [{"id": m.pk, "name": m.name, "status": m.status} for m in rows]})


@operator_required
@require_GET
def farmers(request):
    query = request.GET.get("q", "").strip()
    if len(query) < 2:
        return JsonResponse({"farmers": []})
    rows = Farmer.objects.order_by("name", "pk")
    phone = normalize_indian_phone(query)
    rows = matching_mobile_numbers(rows, phone) if phone else rows.filter(name__icontains=query)
    return JsonResponse({"farmers": [{"id": f.pk, "name": f.name, "phone": f.phone} for f in rows[:10]]})


@operator_required
@require_POST
def diesel(request):
    data = payload(request)
    machine_id = int(required(data, "machine_id"))
    machine = Machine.objects.filter(pk=machine_id).first()
    if machine is None:
        return error("Machine not found.", 404)
    job_id = data.get("job_id")
    job = own_job(request.operator, int(job_id)) if job_id else None
    if job_id and (job is None or job.assignment.machine_id != machine_id):
        return error("Job not found for this machine.", 404)
    when = datetime.fromisoformat(data["filled_at"]) if data.get("filled_at") else timezone.now()
    litres, cost = required(data, "litres"), required(data, "cost")
    if data.get("filled_at"):
        # A queued fill carries its own timestamp, so the same fill sent twice is recognised and not recorded twice.
        same = DieselFill.objects.filter(machine=machine, job=job, filled_at=when, litres=Decimal(str(litres)), cost=Decimal(str(cost))).first()
        if same is not None:
            return JsonResponse(diesel_data(same, replayed=True))
    fill = record_diesel_fill(machine=machine, job=job, operator=request.operator, litres=litres, cost=cost, filled_at=when)
    return JsonResponse(diesel_data(fill), status=201)


def diesel_data(fill, **extra):
    return {"id": fill.pk, "machine_id": fill.machine_id, "job_id": fill.job_id,
            "litres": str(fill.litres), "cost": str(fill.cost), "filled_at": fill.filled_at.isoformat(), **extra}


@operator_required
@require_POST
def breakdown(request):
    data = payload(request)
    machine_id = int(required(data, "machine_id"))
    machine = Machine.objects.exclude(status=Machine.Status.RETIRED).filter(pk=machine_id).first()
    if machine is None:
        return error("Machine not found.", 404)
    fault = str(required(data, "description")).strip()
    if len(fault) > 500:
        return error("Description is too long.", 400)
    # The same report sent twice (queued offline) is answered with the open breakdown, not an error.
    open_report = Breakdown.objects.filter(machine=machine, resolved_at__isnull=True, reported_by=request.operator, description=fault).first()
    if open_report is not None:
        return JsonResponse({"id": open_report.pk, "machine_id": machine.pk, "status": "BROKEN", "replayed": True})
    item = report_breakdown(machine, fault, reported_by=request.operator)
    return JsonResponse({"id": item.pk, "machine_id": machine.pk, "status": "BROKEN"}, status=201)


@operator_required
@require_GET
def tools(request):
    return JsonResponse({"tools": [{"id": t.pk, "name": t.name, "kind": t.kind,
                                     "daily_rate": str(t.daily_rate), "deposit": str(t.deposit)} for t in available_tools()]})


@operator_required
@require_GET
def checkouts(request):
    overdue = request.GET.get("overdue") == "true"
    rows = overdue_checkouts() if overdue else active_checkouts()
    return JsonResponse({"checkouts": [{"id": c.pk, "tool_id": c.tool_id, "tool": c.tool.name,
                                         "farmer_id": c.farmer_id, "farmer": c.farmer.name,
                                         "due_back": c.due_back.isoformat(), "overdue": c.is_overdue} for c in rows]})


@operator_required
@require_POST
def checkout(request):
    data = payload(request)
    tool = Tool.objects.filter(pk=int(required(data, "tool_id"))).first()
    farmer = Farmer.objects.filter(pk=int(required(data, "farmer_id"))).first()
    if tool is None or farmer is None:
        return error("Tool or farmer not found.", 404)
    item = checkout_tool(tool=tool, farmer=farmer, due_back=date.fromisoformat(required(data, "due_back")),
                         condition_out=data.get("condition_out", ""), expected_rate=Decimal(required(data, "expected_rate")),
                         expected_deposit=Decimal(required(data, "expected_deposit")))
    return JsonResponse({"id": item.pk, "tool_id": item.tool_id, "farmer_id": item.farmer_id,
                         "due_back": item.due_back.isoformat(), "deposit_collected": str(item.deposit_collected)}, status=201)


def checkout_preview_data(checkout, data):
    result = return_preview(checkout, condition_in=data.get("condition_in", ""),
                            damage_deduction=data.get("damage_deduction", "0"))
    return {key: str(result[key]) for key in ("daily_rate", "rental_amount", "late_amount", "damage_deduction", "deposit_collected", "refundable", "outstanding")} | {
        "rental_days": result["rental_days"], "overdue_days": result["overdue_days"], "returned_at": result["returned_at"].isoformat()
    }


@operator_required
@require_POST
def return_summary(request, pk):
    item = active_checkouts().filter(pk=pk).first()
    if item is None:
        return error("Active checkout not found.", 404)
    return JsonResponse({"preview": checkout_preview_data(item, payload(request))})


@operator_required
@require_POST
def return_checkout(request, pk):
    item = active_checkouts().filter(pk=pk).first()
    if item is None:
        return error("Active checkout not found.", 404)
    data = payload(request)
    returned, bill = return_tool(checkout=item, condition_in=data.get("condition_in", ""),
                                 damage_deduction=data.get("damage_deduction", "0"),
                                 returned_at=datetime.fromisoformat(data["returned_at"]) if data.get("returned_at") else None,
                                 refund_amount=data.get("refund_amount", "0"),
                                 refund_method=data.get("refund_method", ""),
                                 refund_reference=data.get("refund_reference", ""))
    summary = return_preview(returned, returned_at=returned.returned_at,
                             condition_in=returned.condition_in, damage_deduction=returned.damage_deduction)
    return JsonResponse({"id": returned.pk, "returned_at": returned.returned_at.isoformat(),
                         "refundable_deposit": str(summary["refundable"]),
                         "deposit_refunded": str(returned.deposit_refunded),
                         "rental_amount": str(summary["rental_amount"]),
                         "late_amount": str(summary["late_amount"]),
                         "damage_deduction": str(summary["damage_deduction"]),
                         "bill_number": bill.number if bill else None})


@operator_required
@require_POST
def remind(request, pk):
    result = send_overdue_tool_reminder(pk)
    if result == "invalid":
        return error("Overdue checkout not found.", 404)
    if result == "recent":
        return error("A reminder was attempted recently.", 409)
    return JsonResponse({"status": result})
