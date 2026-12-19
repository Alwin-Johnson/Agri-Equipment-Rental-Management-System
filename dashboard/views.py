from django.shortcuts import render

from bookings.models import Booking
from core.models import Farmer, Machine


def home(request):
    return render(request, "dashboard/home.html", {
        "machine_count": Machine.objects.count(),
        "farmer_count": Farmer.objects.count(),
        "open_booking_count": Booking.objects.exclude(
            status__in=(Booking.Status.COMPLETED, Booking.Status.CANCELLED),
        ).count(),
    })
