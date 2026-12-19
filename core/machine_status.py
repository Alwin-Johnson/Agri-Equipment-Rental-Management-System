MACHINE_STATUSES = (
    ("Broken", "pill--broken"), ("In service", "pill--scheduled"),
    ("Service overdue", "pill--overdue"), ("Service soon", "pill--soon"),
    ("Ready", "pill--ready"), ("Retired", "pill--cancelled"),
)


def machine_row(machine):
    remaining = machine.service_due_in_hours
    interval = machine.machine_type.service_interval_hours
    used_pct = max(0, min(100, (interval - remaining) * 100 / interval)) if interval else 100
    if machine.status == machine.Status.BROKEN:
        index = 0
    elif machine.status == machine.Status.IN_SERVICE:
        index = 1
    elif machine.status == machine.Status.RETIRED:
        index = 5
    elif machine.is_service_overdue:
        index = 2
    elif remaining <= 20:
        index = 3
    else:
        index = 4
    status, status_class = MACHINE_STATUSES[index]
    return {
        "machine": machine, "status": status, "status_class": status_class,
        "remaining": remaining, "hours": abs(remaining), "used_pct": used_pct,
    }
