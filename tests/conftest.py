from decimal import Decimal

import pytest

from bookings.models import RainfallReading
from core.models import District, Farmer, MachineType, Village
from django.utils import timezone


@pytest.fixture(autouse=True)
def no_osrm(settings):
    """Tests never call the OSRM road-travel service. Tests that need it set OSRM_URL and mock httpx."""
    settings.OSRM_URL = ""


@pytest.fixture
def village(db):
    district = District.objects.create(name="Indore", bigha_to_acre=Decimal("0.6198"))
    return Village.objects.create(name="Simrol", district=district)


@pytest.fixture
def farmer(village):
    return Farmer.objects.create(name="Meera Patel", phone="9000000001", village=village)


@pytest.fixture
def machine_type(db):
    return MachineType.objects.create(
        name="Seed drill", code="seed-drill", billing_unit=MachineType.BillingUnit.ACRE,
        rate=Decimal("500.00"), needs_rain_to_open=True,
    )


@pytest.fixture
def rained_village(village):
    """The village has had 100 mm of rain this season, so rain-dependent bookings are ready to assign."""
    RainfallReading.objects.create(
        village=village, date=timezone.localdate(), mm=Decimal("100.0"), source=RainfallReading.Source.MANUAL,
    )
    return village


@pytest.fixture(autouse=True)
def no_background_bill_delivery(monkeypatch):
    # Issued bills start a delivery thread after commit. Tests that need it call it directly (billing.delivery.RUN_SYNC).
    monkeypatch.setattr("billing.delivery.deliver_bill_async", lambda bill_id: None)
