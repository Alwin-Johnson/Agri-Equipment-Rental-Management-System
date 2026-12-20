"""Job proof for staff pages: meter photos, field photo, stoppage and location, skipping missing files."""


def _photo_url(field):
    """URL of an uploaded photo, or None when nothing is stored or the file is gone from storage."""
    if not field:
        return None
    try:
        return field.url if field.storage.exists(field.name) else None
    except OSError:
        return None


def job_proof(job):
    """Proof for one job, or None when there is no job."""
    if job is None:
        return None
    location = ""
    if job.lat is not None and job.lng is not None:
        lat, lng = f"{job.lat:.6f}", f"{job.lng:.6f}"
        location = f"https://www.openstreetmap.org/?mlat={lat}&mlon={lng}#map=16/{lat}/{lng}"
    proof = {
        "start_photo": _photo_url(job.start_photo),
        "end_photo": _photo_url(job.end_photo),
        "field_photo": _photo_url(job.field_photo),
        "stoppage_minutes": job.stoppage_minutes,
        "location_url": location,
        "confirmed_via": job.get_confirmed_via_display() if job.confirmed_via else "",
        "confirmed_at": job.confirmed_at,
        "signature_url": _photo_url(job.farmer_signature),
    }
    proof["has_media"] = bool(proof["start_photo"] or proof["end_photo"] or proof["field_photo"])
    return proof
