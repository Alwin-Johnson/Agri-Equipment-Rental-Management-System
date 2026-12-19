from django.contrib import messages
from django.db.models import OuterRef, Subquery
from django.shortcuts import redirect
from django.views.decorators.http import require_http_methods, require_POST

from config.page_views import list_page
from core.models import Village
from core.roles import staff_required
from .forms import RainfallFilters, RainfallReadingForm
from .models import RainfallReading
from .rain import fetch_rainfall, format_mm, rain_totals, record_reading
from .scheduling import day_label


@staff_required
@require_http_methods(["GET", "POST"])
def rainfall(request):
    reading_form = RainfallReadingForm(request.POST or None)
    if request.method == "POST" and reading_form.is_valid():
        data = reading_form.cleaned_data
        record_reading(data["village"], data["date"], data["mm"])
        messages.success(request, f"Rain saved for {data['village']} on {day_label(data['date'])}: {format_mm(data['mm'])} mm.")
        return redirect("bookings:rain")
    filters = RainfallFilters(request.GET, label_suffix="")
    filters.is_valid()
    readings = RainfallReading.objects.filter(village=OuterRef("pk")).order_by("-date", "-pk")
    villages = Village.objects.select_related("district").annotate(
        last_date=Subquery(readings.values("date")[:1]),
        last_source=Subquery(readings.values("source")[:1]),
    ).order_by("district__name", "name", "pk")
    if district := filters.cleaned_data.get("district"):
        villages = villages.filter(district=district)
    village_ids = list(villages.order_by().values_list("pk", flat=True))
    return list_page(request, "bookings/rain", villages, filters, heading="Rainfall",
                     reading_form=reading_form, rain_by_village=rain_totals(village_ids),
                     empty_message="No villages match this district.")


FETCH_DAYS = 7


@staff_required
@require_POST
def fetch_latest_rain(request):
    """Run the same Open-Meteo fetch as ``manage.py fetch_rainfall``. Manual readings are kept."""
    try:
        result = fetch_rainfall(days=FETCH_DAYS, timeout=5)
    except Exception:
        messages.error(request, "Could not fetch rain: the weather service did not answer. Try again, or record rain by hand.")
        return redirect("bookings:rain")
    skipped = result.failures + result.villages_without_coordinates
    summary = (
        f"Fetched {result.readings_saved} reading{'s' if result.readings_saved != 1 else ''} "
        f"for {result.villages_fetched} village{'s' if result.villages_fetched != 1 else ''}; "
        f"{skipped} village{'s' if skipped != 1 else ''} skipped"
    )
    if result.skipped_manual:
        summary += f"; {result.skipped_manual} manual reading{'s' if result.skipped_manual != 1 else ''} kept"
    if result.failures and not result.villages_fetched:
        messages.error(request, f"Could not fetch rain: the weather service did not answer. {summary}.")
    else:
        messages.success(request, f"{summary}.")
    return redirect("bookings:rain")
