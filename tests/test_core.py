from decimal import Decimal

from core.models import Machine, MachineType


def test_machine_is_service_overdue_at_the_service_interval():
    machine = Machine(
        machine_type=MachineType(),
        engine_hours=Decimal("349.99"),
        last_service_engine_hours=Decimal("100.00"),
    )
    assert machine.service_due_in_hours == Decimal("0.01")
    assert machine.is_service_overdue is False

    machine.engine_hours = Decimal("350.00")
    assert machine.service_due_in_hours == Decimal("0.00")
    assert machine.is_service_overdue is True

    machine.engine_hours = Decimal("350.01")
    assert machine.is_service_overdue is True
