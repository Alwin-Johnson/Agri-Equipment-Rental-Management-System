from decimal import Decimal

import pytest

from core.models import District, Farmer, MachineType, Village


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
