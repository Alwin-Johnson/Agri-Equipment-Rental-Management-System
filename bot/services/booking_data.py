"""Database access for the farmer booking conversation."""

from datetime import date
from decimal import Decimal

from bookings.models import Booking
from bookings.services import create_booking_from_bot
from core.models import District, FarmField, Farmer, Machine, MachineType, TelegramBookingLimits, Village


def active_machine_types() -> list[MachineType]:
    active_ids = Machine.objects.exclude(status=Machine.Status.RETIRED).values("machine_type_id")
    return list(MachineType.objects.filter(pk__in=active_ids).order_by("name", "pk"))


def get_active_machine_type(machine_type_id: int) -> MachineType | None:
    active_ids = Machine.objects.exclude(status=Machine.Status.RETIRED).values("machine_type_id")
    return MachineType.objects.filter(pk=machine_type_id, pk__in=active_ids).first()


def village_choices(farmer_id: int, district_id: int | None = None) -> tuple[list[Village], bool]:
    farmer = Farmer.objects.select_related("village__district").get(pk=farmer_id)
    if district_id is None:
        if farmer.village_id:
            district_id = farmer.village.district_id
        else:
            first_district = District.objects.order_by("name", "pk").first()
            district_id = first_district.pk if first_district else None
    if district_id is None:
        return [], False
    villages = list(Village.objects.filter(district_id=district_id).order_by("name", "pk"))
    if farmer.village_id and farmer.village.district_id == district_id:
        villages.sort(key=lambda item: (item.pk != farmer.village_id, item.name, item.pk))
    has_other_districts = District.objects.count() > 1
    return villages, has_other_districts


def saved_fields(farmer_id: int) -> list[FarmField]:
    """The farmer's saved fields, newest first."""
    return list(FarmField.objects.filter(farmer_id=farmer_id).select_related("village")[:6])


def get_saved_field(farmer_id: int, field_id: int) -> FarmField | None:
    return FarmField.objects.filter(farmer_id=farmer_id, pk=field_id).first()


def all_districts() -> list[District]:
    return list(District.objects.order_by("name", "pk"))


def get_village(village_id: int) -> Village | None:
    return Village.objects.select_related("district").filter(pk=village_id).first()


def area_exceeds_limit(village_id: int, area_value: Decimal, area_unit: str, max_acres: Decimal | None = None) -> bool:
    village = Village.objects.select_related("district").get(pk=village_id)
    if max_acres is None:
        max_acres = TelegramBookingLimits.current().max_area_acres
    return Booking.calculate_acres(area_value, area_unit, village) > max_acres


def summary_data(machine_type_id: int, village_id: int) -> tuple[MachineType, Village]:
    machine_type = MachineType.objects.get(pk=machine_type_id)
    village = Village.objects.select_related("district").get(pk=village_id)
    return machine_type, village


def create_booking(draft: dict) -> Booking:
    farmer = Farmer.objects.get(pk=draft["farmer_id"])
    machine_type = MachineType.objects.get(pk=draft["machine_type_id"])
    village = Village.objects.select_related("district").get(pk=draft["village_id"])
    return create_booking_from_bot(
        farmer=farmer,
        machine_type=machine_type,
        village=village,
        area_value=Decimal(draft["area_value"]),
        area_unit=draft["area_unit"],
        preferred_from=date.fromisoformat(draft["preferred_from"]),
        preferred_to=date.fromisoformat(draft["preferred_to"]),
        raw_message=draft.get("raw_message", ""),
        crop=draft.get("crop", ""),
        source=draft.get("source", Booking.Source.TELEGRAM_BUTTONS),
    )
