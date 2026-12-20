"""Find the DEMO scenario bookings by the `DEMO` line in Booking.notes (written by seed_season).

Runs Django through `manage.py shell -c` so it uses the same .env as the server.
Classification is by keywords in the note, never by guessing ids:

  double     "already booked"        the booking where the busy machine is refused
  travel     "travel"                the booking 12+ km away from the busy machine's last job
  operator   "operator is refused"   the booking where the busy operator is refused
  rain       "waiting for rain"      sowing bookings that wait for 100 mm
  breakdown  "re-planned after a breakdown"   scheduled on the machine that will break
  group      "sarpanch group"        the BookingGroup (notes)
  signature  "press Complete"        in-progress combine job (operator portal / farmer signature)
  portal     "press Start"           scheduled job to start in the operator portal

Usage: uv run python demo/lookup.py   (prints JSON)
"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

CODE = r'''
import json, re
from datetime import datetime, time, timedelta
from django.utils import timezone
from bookings.models import Assignment, Booking, BookingGroup

def tag(n):
    m = re.search(r"DEMO\s+(\d+[a-z]?)", n or "")
    return m.group(1) if m else None

def cls(note):
    low = note.lower()
    if "operator is refused" in low: return "operator"
    if "travel" in low and "refused" in low: return "travel"
    if "already booked" in low: return "double"
    if "waiting for rain" in low: return "rain"
    if "re-planned after a breakdown" in low: return "breakdown"
    if "press complete" in low: return "signature"
    if "press start" in low: return "portal"
    return None

def row(b):
    a = b.assignments.filter(is_active=True).first()
    return {
        "id": b.pk, "status": b.status, "note": b.notes, "village": b.village.name, "village_id": b.village_id,
        "lat": float(b.village.lat or 0), "lng": float(b.village.lng or 0), "farmer": b.farmer.name, "machine_type": b.machine_type.name,
        "assignment": a and {"machine": a.machine.name, "machine_id": a.machine_id, "operator": a.operator.name,
                             "operator_id": a.operator_id, "start": timezone.localtime(a.slot.lower).isoformat(), "end": timezone.localtime(a.slot.upper).isoformat()},
    }

out = {"kinds": {}, "group": None, "busy": {}, "count": 0}
rows = list(Booking.objects.filter(notes__contains="DEMO").select_related("village", "farmer", "machine_type").order_by("pk"))
out["count"] = len(rows)
for b in rows:
    k = cls(b.notes)
    if k: out["kinds"].setdefault(k, []).append(row(b))
tomorrow = timezone.localdate() + timedelta(days=1)
out["tomorrow"] = tomorrow.isoformat()
# The busy job a refusal booking clashes with: its note names "<machine> ... assign" (1b/2) or "<operator> is busy" (3a).
def busy_for(kind):
    for b in rows:
        t = tag(b.notes)
        if t and t.endswith("a") and "is busy" in b.notes.lower() and b.assignments.filter(is_active=True).exists():
            if kind in ("double", "travel") and t.startswith("1"): return b
            if kind == "operator" and t.startswith("3"): return b
for kind in ("double", "travel", "operator"):
    busy = busy_for(kind)
    if busy:
        r = row(busy)
        out["busy"][kind] = r
        if kind == "operator":
            # DEMO 3b names the free spare machine: "assign <machine> with <operator>".
            for target in out["kinds"].get("operator", []):
                m = re.search(r"assign (.+?) with ", target["note"])
                if m: target["spare_machine"] = m.group(1)
        if kind == "travel":
            from bookings.travel import road_travel, travel_minutes
            for target in out["kinds"].get("travel", []):
                dest = Booking.objects.get(pk=target["id"]).village
                minutes = road_travel([busy.village], dest)[busy.village.pk][0] or travel_minutes(busy.village, dest) or 0
                target["travel_minutes"] = minutes
                target["origin"] = busy.village.name
                target["machine"] = r["assignment"]["machine"]
for g in BookingGroup.objects.filter(notes__contains="DEMO"):
    out["group"] = {"id": g.pk, "name": g.name, "village": g.village.name, "village_id": g.village_id}
print("JSON:" + json.dumps(out, default=str))
'''


def find():
    proc = subprocess.run([sys.executable, "manage.py", "shell", "-c", CODE], cwd=ROOT, capture_output=True, text=True)
    for line in proc.stdout.splitlines():
        if line.startswith("JSON:"):
            return json.loads(line[5:])
    sys.exit(f"lookup failed:\n{proc.stdout[-500:]}\n{proc.stderr[-800:]}")


if __name__ == "__main__":
    print(json.dumps(find(), indent=2, default=str))
