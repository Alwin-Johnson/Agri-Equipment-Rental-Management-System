# Operator API

Session authenticated JSON and multipart endpoints used by the phone portal. The API is mounted at `/operator/api/`. Job endpoints only expose active assignments linked to the signed in operator. All POST requests require Django CSRF protection.

## Session and errors

1. `GET /operator/api/session/` sets the CSRF cookie and returns `{"authenticated": false, "csrf_token": "token"}` for a signed out visitor. Send the cookie and token on subsequent requests (`X-CSRFToken` for JavaScript requests).
2. `POST /operator/api/login/` accepts JSON or form data with `username` and `password`. Success returns `{"id": 12, "name": "Operator name"}` and sets the session cookie. Invalid credentials return `401`; a login without an active linked Operator profile returns `403`.
3. `POST /operator/api/logout/` clears the session and returns `{"signed_out": true}`.
4. `GET /operator/api/profile/` returns the linked profile: `{"id": 12, "name": "Operator name", "phone": "9000000000"}`.

Errors use `{"error": "Human-readable message"}`. Common statuses are `400` invalid input, `401` no session, `403` wrong role or missing profile, and `404` resource not found. Unsupported HTTP methods return `405`.

POST bodies may be JSON objects or form data. Endpoints accepting photos require `multipart/form-data`; JPEG/PNG uploads must be under 10 MB. Numeric values are returned as decimal strings. Times are ISO 8601 timestamps.

## Jobs

| Method and path | Request | Response |
| --- | --- | --- |
| `GET /jobs/?scope=today` | `scope` is `today`, `upcoming`, `active`, or `completed` (defaults to `today`). | `{"jobs": [job, ...]}` |
| `GET /jobs/{job_id}/` | None. Only jobs belonging to the signed in operator are visible. | A job object. |
| `POST /assignments/{assignment_id}/start/` | `reading` (required), optional `confirm=true`, `latitude`, `longitude`, and multipart `photo`. | Without confirm: `{"preview": {...}}`. Confirmed first start: `201 {"job": job}`; replay: `200 {"job": job, "replayed": true}`. |
| `POST /meter-read/` | Multipart JPEG field `photo`. | `{"reading": "123.45"}`. If AI is unavailable, returns `422` so the client can request a typed reading. An uncertain reading may be `null`. |
| `POST /jobs/{job_id}/complete/` | `end_reading`, `acres`, optional `stoppage_minutes`, `latitude`, `longitude`, multipart `end_photo` and `field_photo`; send `confirm=true` to commit. | Without confirm: `{"preview": {...}}`. Completed: `{"job_id": 3, "status": "COMPLETED", "bill": {"number": "KS-2026-00001", "total": "1000.00"}, "notification": "attempted_after_commit"}`. Replay returns `"replayed": true`. |
| `POST /jobs/{job_id}/location/` | `latitude`, `longitude`. | `{"job_id": 3, "latitude": "22.70", "longitude": "75.85"}`. |

A job object contains `assignment_id`, `job_id`, `booking_id`, `status`, machine/farmer/village objects, scheduled start/end, area, meter readings, acres, stoppage, GPS coordinates and notes. Start and completion support offline retries.

## Field operations

| Method and path | Request | Response |
| --- | --- | --- |
| `GET /machines/` | None. | `{"machines": [{"id": 1, "name": "Tractor", "status": "AVAILABLE"}]}`; retired machines are omitted. |
| `GET /farmers/?q={query}` | Search by at least two characters. | `{"farmers": [{"id": 1, "name": "Farmer", "phone": "9000000000"}]}` (up to 10). |
| `POST /diesel/` | `machine_id`, `litres`, `cost`; optional `job_id`, ISO `filled_at`. | Fill details; `201` new, `200` same timestamped fill replay. |
| `POST /breakdowns/` | `machine_id`, `description` (up to 500 characters). | `{"id": 1, "machine_id": 2, "status": "BROKEN"}`; an identical open report replay returns `200` with `replayed: true`. |

## Tool rentals

| Method and path | Request | Response |
| --- | --- | --- |
| `GET /tools/` | None. | Available tools and their daily rate/deposit. |
| `GET /checkouts/` | Optional `?overdue=true`. | Active checkout list. |
| `POST /checkouts/new/` | `tool_id`, `farmer_id`, ISO date `due_back`, `expected_rate`, `expected_deposit`; optional `condition_out`. | `201` with checkout ID and deposit collected. |
| `POST /checkouts/{id}/preview/` | Optional `condition_in`, `damage_deduction`. | `{"preview": {"rental_amount": "300.00", "late_amount": "0.00", "refundable": "500.00", "outstanding": "300.00", ...}}`. |
| `POST /checkouts/{id}/return/` | Optional `condition_in`, `damage_deduction`, ISO `returned_at`, `refund_amount`, `refund_method` (`CASH`, `UPI`, `OTHER`), `refund_reference`. | Return, bill, calculated refundable amount, and actual `deposit_refunded`. A positive refund requires a method. Staff can record any remaining refund later from Tools. |
| `POST /checkouts/{id}/remind/` | Empty body. | `{"status": "SENT"}` or a logged delivery outcome; invalid/non-overdue is `404`, recent attempt is `409`. |
