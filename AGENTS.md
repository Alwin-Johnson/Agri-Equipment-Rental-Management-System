# AGENTS.md

Guidance for AI coding agents (Codex, Claude Code, opencode, agy) and people working in this repository.

## What this is

KhetSaathi is the back office for Dharti Agri Rentals, a farm-machinery rental business near Indore, built for an Odoo hackathon final. Farmers will reach it only through a Telegram bot (planned); staff use the web app and Django admin.

## Commands

```sh
docker compose up -d        # or: podman compose up -d  (PostgreSQL 18 on host port 5433)
cp .env.example .env
uv sync
uv run python manage.py migrate
uv run python manage.py runserver      # dashboard at /, admin at /admin/
uv run python manage.py createsuperuser
```

- `uv run python manage.py seed_season` runs after `seed_demo` and adds a season of history (1 June to yesterday: jobs, bills, payments, diesel, services, breakdowns, August tool rentals, daily rainfall) plus labelled live demo scenarios (`DEMO 1` to `DEMO 12` in booking notes: double-booking and travel refusals, rain rule, fair queue, breakdown re-plan, operator portal jobs, tools, missed calls, a sarpanch group). It ends by printing a demo cheat sheet with booking IDs and URLs. It is idempotent (everything is marked `[season]`; a second run prints "Season data already exists."), runs in one transaction, and never writes `NotificationLog` rows or sends messages. `--scale 0.1` generates a shorter history.
- `seed_season` leaves Telegram-linked farmers and all logins alone. It does touch seed_demo's machines (`engine_hours`, `last_service_engine_hours`, so meters match the new history) and adds Combine to the demo `operator` login's operator so the in-progress combine job is valid.
- If `migrate` reports InconsistentMigrationHistory for core after pulling main on 20 Dec, run `uv run python manage.py repair_migration_history` once, then `migrate`. Never rename or delete a migration that is already on main.
- `createsuperuser` needs a real TTY. Without one: `DJANGO_SUPERUSER_PASSWORD=... uv run python manage.py createsuperuser --noinput --username ... --email ...`
- The Postgres image mounts its volume at `/var/lib/postgresql`, so moving from the old 17 volume needs `compose down -v` (this deletes the data).
- Tests: `uv run pytest -q`. One test: `uv run pytest tests/test_bookings.py::test_active_assignments_cannot_overlap_on_same_machine`.
- Tests need the Postgres container running. pytest-django creates its own test database, and the exclusion constraints and range fields are Postgres-only, so there is no SQLite fallback.
- Migration check: `uv run python manage.py makemigrations --check --dry-run`
- Settings are read from `.env` by django-environ (`config/settings.py`). See `.env.example` for database, UPI, notification and road-travel (`OSRM_URL`) settings. `GEMINI_API_KEY` and `GROQ_API_KEY` are reserved for the AI app. For a demo tunnel or deployment, set `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS` and `BEHIND_HTTPS_PROXY` (all empty by default; see `.env.example`).

### Local credentials (development only)

- **PostgreSQL** (from `compose.yaml` / `.env.example`): host `localhost`, port `5433`; user, password and database all `khetsaathi`.
- **Demo logins** after `uv run python manage.py seed_demo` (use `--reset-passwords` to apply the password to existing demo users):

  | Username | Role | Password | Lands on |
  | --- | --- | --- | --- |
  | `owner` | Owner | `demo1234` | `/business/` |
  | `office` | Admin (office manager) | `demo1234` | `/` (Today) |
  | `operator` | Operator (linked to a demo operator with jobs today) | `demo1234` | `/operator/` |

- **Superuser:** create your own with `createsuperuser`. It counts as Owner and has full Django admin.
- These are for local development and demos only. On any deployed copy, set `DEMO_PASSWORD` to a strong value (seed_demo refuses the default when `DEBUG=False`). API keys (`TELEGRAM_BOT_TOKEN`, `WHATSAPP_TOKEN`, `GEMINI_API_KEY`, `GROQ_API_KEY`) go in `.env` only and are never committed.

## Architecture

### Apps and owners

From the README ownership table:
- A owns `core` (districts, villages, farmers, machines, operators) and `bookings`.
- B owns `bot` and `operations`.
- C owns `ai`, `billing`, `notifications` and `dashboard`.

`ai` is still a skeleton (`apps.py` only, no models).
- `bot`: python-telegram-bot in polling mode, run via `uv run python manage.py run_telegram_bot`. Linked farmers can choose Hindi/English, book equipment by buttons or voice note, list or cancel their bookings, view unpaid bills, and confirm or dispute completed jobs. Linked operators can view today's jobs, start and complete jobs (with hour-meter photos or typed readings), and report breakdowns. Linked mechanics (matched by phone through the same shared-contact step) get breakdown alerts and can tap **On my way** (see Mechanic breakdown alerts). The same operator work is also available in the offline web portal (see Operator portal).
- Screens: handlers show steps through `bot/services/screen.py`. Tapping an inline button edits that message into the next step (`show()`); typed, photo and voice answers send a new message and strip the old prompt's inline buttons. Reply keyboards, other chats, notifications and photos always stay new messages. Booking steps, My Bookings, bills, language and help carry a `◀ Back` button (`book:back` inside the booking conversation, `menu:home` elsewhere).
- The farmer's **Where is my machine?** screen (`bot/handlers/tracking.py`) shows open booking status, assignment, scheduled time, breakdown state and the last job location recorded by the operator. It is not a live location feed.
- Greetings (hi, hello, hey, namaste, namaskar, ram ram, नमस्ते, नमस्कार, हाय, हेलो, राम राम; whole message, any case, trailing punctuation or emoji ignored) run the `/start` handler. Inside the booking conversation they act as the `/start` fallback (cancel the draft, show the menu) and are never taken as an answer to a free-text step.
- `ai`: Gemini free tier with Groq as fallback, for voice note → booking (`ai.ai.voice_to_booking`) and hour-meter photo → number (`ai.ai.read_hour_meter`). Every AI step has a manual fallback.

### Booking lifecycle

`Booking` (bookings) → `Assignment` (bookings; machine + operator + `slot` DateTimeRange) → `Job` (operations; meter readings, acres, farmer confirmation) → `BillLine` → `Bill` (billing).

- A `Booking` can have many assignments, with history retained and at most one active assignment enforced by `one_active_assignment_per_booking`. `Job` is one-to-one with `Assignment`.
- Status transitions are enforced in `bookings/status.py` (`ALLOWED`, `can_transition`, `allowed_next`, `transition`, `InvalidTransition`): `REQUESTED → {QUEUED, SCHEDULED, CANCELLED}`, `QUEUED → {SCHEDULED, CANCELLED}`, `SCHEDULED → {IN_PROGRESS, QUEUED, CANCELLED}`, `IN_PROGRESS → {COMPLETED}`, with `COMPLETED` and `CANCELLED` terminal. `transition()` locks the row with `select_for_update()` inside `transaction.atomic()` and updates only `status` and `updated_at`.
- Job execution and breakdown logic lives in `operations/services.py` (`start_job`, `complete_job`, `report_breakdown`), and automatic bill creation on job completion lives in `billing/services.py` (`create_bill_for_job`). Completing a job saves the end reading, photo, and acres, transitions the booking to `COMPLETED`, and creates an `ISSUED` bill in one transaction.

### Sowing rain rule

Bookings with `requires_rain` (from `MachineType.needs_rain_to_open`) wait until their village has 100 mm of `RainfallReading` since the most recent 1 June (IST); the rule and its helpers live in `bookings/rain.py`. `assign` and `assign_group` refuse a waiting booking unless the staff member ticks "Field is ready (farmer confirmed)", which appends a `Rain rule overridden by …` line to `booking.notes`. Readings come from the Rainfall page (MANUAL) or `uv run python manage.py fetch_rainfall` (API, which never overwrites a MANUAL reading).

Changing a reading reconsiders unstarted rain-dependent assignments and waiting bookings in fair queue order. Affected farmers are notified after the resulting schedule change commits.

Rain can be fetched from the Rainfall page with **Fetch latest rain** (staff, POST). It runs `bookings.rain.fetch_rainfall`, the same function as `fetch_rainfall`, with a 5 s timeout, and reports "Fetched N readings for M villages; K skipped" (a failure shows an error toast). Manual readings are still never overwritten.

### Public fair queue and maps

`/queue/` (`bookings/public_queue.py`) is a read-only page that needs no login, so farmers and sarpanches can check their place. It is PII-safe by design: farmers appear as first name plus last initial with a `KS-<id>` reference, and it never shows phone numbers, notes or amounts. It lists open bookings in fair queue order (oldest first) with each unassigned booking's place in its machine type's queue (filters never renumber places), expected slot (or requested window), status and per-village rain progress toward 100 mm. Filters: `?village=<id>&machine_type=<id>`. The results block polls itself every 60 s over HTMX. A share block gives the absolute URL, a QR (segno) and a WhatsApp link. Staff reach it from the **Public queue** button on Bookings.

Maps use Leaflet 1.9.4, vendored under `static/vendor/leaflet/` (BSD-2, LICENSE included) with OpenStreetMap tiles. `templates/includes/leaflet_map.html` plus `static/js/ks-map.js` read a `map_points` JSON blob (`{"villages": [...], "machines": [...]}`) rendered with `json_script`; there is no API. Village markers are green (100 mm reached), amber (waiting for rain) or grey (no rain-rule bookings). `/schedule/` also plots machines working today at their job village. If Leaflet or the tiles do not load, a notice is shown and the lists still work.

### Breakdown re-plan

When a machine has an open breakdown, the machine page shows **Re-plan affected bookings (N)** (`/bookings/machines/<id>/re-plan/`, staff). `bookings/replan.py`: `affected_bookings` are SCHEDULED bookings with an active assignment on that machine that ends after now, in fair queue order. `preview_replan` runs `scheduler.propose` (with `exclude_machine`) for each in turn inside a transaction that is rolled back, so each proposal counts the earlier ones and nothing is written. The preview page has a checkbox per row (old slot, proposed machine/operator/slot, or "no free slot, back to queue"). `apply_replan` applies the ticked rows in one transaction, each in its own savepoint: the old assignment is set `is_active=False` (never deleted), the new one is created after the same machine/operator clash checks as the assign form, a clash or `IntegrityError` is reported for that booking only, and a booking with no slot moves to `QUEUED` through `bookings/status.py` with a note. Farmers get a Hindi message after commit (`booking_changed:<assignment id>`, or `booking_requeued:...`).

### Mechanic breakdown alerts

`Mechanic` (core; name, phone, `telegram_chat_id`, `is_active`, optional `user`) is managed by Owners in **Settings → Mechanics** (Telegram linked ✓ or not linked). Sharing a phone number with the bot links the chat as a mechanic when the number matches an active Mechanic. That link runs alongside the farmer and operator link, so one number can be both; the farmer/operator behaviour does not change.

`report_breakdown` (`operations/services.py`) sends the alert after commit via `operations/mechanic_alerts.py::alert_mechanics`, to every active linked mechanic. The message is plain text: machine, where (the active job's village, else the base village), the problem, the reporting operator and phone, the number of waiting or affected bookings, and engine hours against service due. It has one **🔧 On my way** button (`brk:ack:<breakdown id>`). Each send is a `NotificationLog` with template key `breakdown_mechanic:<breakdown>:<mechanic>` (no mechanic FK), and an existing key is skipped, so a retry never alerts twice. Mechanic alerts always use Telegram, even when `NOTIFY_CHANNEL=whatsapp`. With no linked mechanic, a `NO_CHANNEL` log `breakdown_reported:<id>` says to link one in Settings. A send failure is logged and never undoes the report.

The first **On my way** tap by an active linked mechanic records `Breakdown.acknowledged_by` (SET_NULL) and `acknowledged_at` (`acknowledge_breakdown`, first tap wins). The tapped alert then shows "Acknowledged by <name> HH:MM" and loses its button. Later taps get "Already taken by <name>". Other mechanics' alert copies keep their button until tapped. The machine page and Today show `Breakdown.mechanic_status_label()`: "Mechanic alerted HH:MM", "Acknowledged by …", "Mechanic alert failed" or "No mechanic linked".

### Follow-up offers (straw reaper after a combine)

`MachineType.follow_up_type` (nullable, `SET_NULL`, related name `offered_after`; editable in Settings → Machine types) names the machine type offered to the farmer after a job of this type completes. `core/migrations/0007` links a type whose name contains "combine" to the single type whose name contains "straw reaper", and `seed_demo` links Combine to Straw reaper. In `bookings/follow_up.py`, `offer_for_job` uses the acres covered (booked area as fallback) and a window of tomorrow to seven days ahead. The job-completed Telegram message then has one more button (`job:follow:<job id>`, Hindi or English by the farmer's language; no button on WhatsApp). Tapping it shows a confirm screen as a new message with Back (`job:follow_yes:<id>` confirms), and `book_follow_up` creates a `REQUESTED` booking (crop "Straw management after combine harvest", `Booking.follow_up_of` set). Only the job's own farmer can book, and only once: a unique constraint on `follow_up_of` backs the check.

### Diesel loss check

`operations/diesel_check.py` compares diesel filled with the engine hours the work took. Each machine type has a diesel norm in litres per engine hour (`MachineType.expected_litres_per_hour`, set in Settings → Machine types; blank means no check). The diesel the work can explain is norm × hours of finished jobs whose start and end overlap the window × `DIESEL_TOLERANCE` (default 1.30, from settings). Litres above that, by at least 10 L, are flagged, with the excess priced at the window's average ₹/L. Fills with no finished work at all are flagged as "filled but no work recorded". A fill linked to a job with recorded hours is also flagged on its own. The check runs over the last 7 days. It shows under Needs attention on Today, as a summary and "⚠ Check" badges on the machine page, and as an "Over norm" mark on the Business machine table (litres per hour against the norm). Machines with no norm are never flagged.

### Travel time and the scheduler

Travel is the straight-line distance between two villages at 25 km/h, rounded up to the next 5 minutes (`bookings/travel.py`). A machine leaves from the village of its previous job that day, or from `Machine.base_village` for the first job. Blank travel on assign and assign-group is worked out this way. `bookings/scheduler.py` (`propose`, `next_in_queue`) only proposes the earliest free slot in queue order (`propose` takes `exclude_machine` for re-plans). A person confirms it through the normal assign form, so the rain rule, clash checks and notifications still apply. The scheduler never creates an assignment itself.

### Double-booking is prevented in the database

`Assignment` has two `ExclusionConstraint`s, `no_machine_double_booking` and `no_operator_double_booking`, both with `condition is_active=True`. They need the `btree_gist` extension, which `bookings/migrations/0001_initial.py` creates with `BtreeGistExtension()`.

- Machines are checked on occupancy: `=` on machine and `&&` on `ks_machine_occupancy(slot, travel_minutes)`, the `slot` extended back by `travel_minutes` (the same rule as `occupancy()` in `bookings/travel.py`). The immutable SQL function is created in `bookings/migrations/0005_machine_occupancy_constraint.py` and keeps the slot's own bounds.
- Operators are checked on `slot` only: they are not busy while the machine travels.

Re-planning means setting the old assignment's `is_active=False` and creating a new one. Never delete an assignment. Code that creates assignments should catch `IntegrityError`.

### Derived fields, computed in `save()`

- `Booking.area_acres`: acres are kept as entered. Bigha is multiplied by `village.district.bigha_to_acre`, because the factor varies by district. The result is rounded to 0.01, half up. On create, `requires_rain` is copied from `machine_type.needs_rain_to_open` if it is unset.
- `BillLine.amount` is quantity × rate, rounded to 0.01, half up.
- `Bill.number` is `KS-<issue year>-<5 digits>`, numbered per issue year. `Bill.save()` allocates it inside a transaction that holds `pg_advisory_xact_lock(hashtext('khetsaathi.bill.number'), year)`. If `number` is already set, nothing is allocated.
- `Job.hours_worked` is a property (end meter minus start meter), not a stored field.

### Conventions

- Money is `DecimalField(max_digits=10, decimal_places=2)`. Acres and hours are `DecimalField(max_digits=8, decimal_places=2)`. Never use floats.
- Each model defines its statuses as a nested `TextChoices`.
- `PROTECT` on financial and history foreign keys (for example `Payment.bill`, `Job.assignment`). `BillLine.bill` is `CASCADE`, so deleting a bill deletes its lines.
- Farm machinery hire is GST-exempt, so bills carry no GST (see the `billing/models.py` docstring).

### Bill PDF

`billing/pdf.py` (`bill_pdf(bill) -> bytes`) renders `templates/billing/bill_pdf.html` with WeasyPrint: a bilingual A4 bill with lines, payments, balance, the UPI QR (from `billing/upi.py`) and any dispute note. Staff get it at `billing:pdf` (`/money/bills/<id>/pdf/`, inline; `?download=1` for an attachment) from the bill page. Farmers get it in the Telegram bot from the Bills screen (`bill:pdf:<id>`, own bills only). It uses the self-hosted Mukta fonts in `static/fonts/`. WeasyPrint needs Pango installed on the server (Debian/Ubuntu `libpango-1.0-0 libpangoft2-1.0-0`, Fedora `pango`). Rendering takes about 1.3 s per bill, so the bot runs it off the event loop.

**Bill format.** The PDF follows the usual Indian bill layout: supplier block, "Bill to" with place of supply, bill number and dates, a lines table with an SAC heading (`9986`, heading only, no unverified 6-digit sub-code), total with amount in words (`billing/words.py`, lakh/crore grouping), the GST exemption note, an authorised-signatory block and a computer-generated line. The supplier details come from optional settings: `BUSINESS_NAME` (defaults to `UPI_PAYEE_NAME`), `BUSINESS_ADDRESS` (use `\n` for new lines), `BUSINESS_PHONE`, `BUSINESS_GSTIN` (uppercased; must be a valid 15-character GSTIN shape or startup fails; see `config/gstin.py`), `BUSINESS_STATE` and `BUSINESS_STATE_CODE` (default Madhya Pradesh, 23). Empty values are not printed. If `BUSINESS_GSTIN` is set the heading is "Bill of Supply" and shows the GSTIN; if empty it is a plain "Bill" with a line saying the business is not registered under GST. Bill numbers are unchanged. The exemption note cites Notification 12/2017-Central Tax (Rate), Sl. No. 54(d), whose entry says "renting or leasing" of agro machinery; whether hire with an operator qualifies should be confirmed with a GST practitioner.

### Missed calls

Most farmers have basic phones and give a missed call. A provider's missed-call number (Exotel, Knowlarity or similar) can call the webhook at `/calls/missed/` (GET or POST, CSRF-exempt). The caller number comes from the first non-empty `From`, `CallFrom`, `caller` or `phone` parameter, in the query string, form body or a JSON body. The request must carry the shared secret `MISSED_CALL_TOKEN` as the `X-KhetSaathi-Token` header or `?token=`. The endpoint answers 503 while the setting is empty, 403 for a wrong or missing token, 400 for a missing or invalid number, and 200 with `{"ok": true, "id": ..., "count": ...}` otherwise.

`bookings/missed_calls.py::record_missed_call` does the work. A number with an OPEN or NO_ANSWER `MissedCall` only bumps `count` and `last_at` (a partial unique constraint enforces one open record per phone). A linked farmer with Telegram gets one Hindi acknowledgement after commit, on the first call of a new record only. Staff work the list on Today (**Missed calls to call back**): Call (`tel:`), **Start booking** (the booking form with the farmer and `source=MISSED_CALL`, or the farmer form with the phone filled in for a new caller), **No answer** (counts an attempt) and **Close** (optional note). Saving that booking marks the call `BOOKED` and links the booking. The full history is at `/bookings/missed-calls/`.

Demo without a provider or tunnel: `uv run python manage.py simulate_missed_call +919000000002`. Or with curl (the token is whatever `MISSED_CALL_TOKEN` is set to):

```sh
curl -X POST http://localhost:8000/calls/missed/ -H "X-KhetSaathi-Token: $MISSED_CALL_TOKEN" -d From=+919000000002
```

### Farmer landing page

`/` (`dashboard/landing.py`, `templates/landing.html`, `static/css/landing.css`) is the public farmer page for anonymous visitors. Signed-in users get the same Today, Business or 403 responses as before. The page has a `tel:` call button for `BUSINESS_PHONE` (hidden when empty, with the office address shown instead) and a `t.me/<TELEGRAM_BOT_USERNAME>` button (hidden when empty), then rates from `MachineType`, three steps, a link to `/queue/` and a staff sign-in link. It uses app.css tokens and the self-hosted Mukta font, has no images, no external assets and no script beyond the theme line. Its only settings are `BUSINESS_NAME`, `BUSINESS_ADDRESS`, `BUSINESS_PHONE` and `TELEGRAM_BOT_USERNAME` (see `.env.example`).

### Notifications

`NOTIFY_CHANNEL` selects Telegram by default or WhatsApp Cloud API in production. Telegram can reach farmers after they link their chats through the bot. Business-initiated WhatsApp messages outside the 24-hour window require an approved template. Map each message type to its approved name with `WHATSAPP_TEMPLATES` (see README).

Every automatic attempt and manual WhatsApp handoff is recorded in `NotificationLog`. Assigning, saving a replacement assignment and cancelling send Hindi messages after commit. Staff can send individual bill reminders from Money or a bill, and can open a manual WhatsApp message when automatic delivery fails.

Farmer texts for staff changes live in `notifications/farmer_updates.py` (one builder per event, Hindi unless the farmer chose English). Each one names the booking as `KS-<id>` and is sent after commit with a unique `template_key`, so a replay never sends twice:

- Staff create a booking (`booking_received:<id>`): machine, village, acres, dates and queue place. Bookings made in the bot are confirmed in chat and get no second message.
- Staff edit a booking (`booking_edited:<id>:<stamp>`): only when machine type, village, area or dates actually change.
- Moved back to the queue from the booking page (`booking_queued:<id>:<stamp>`): queue place.
- Assigned, or a replacement assignment (`booking_confirmed:<assignment>` / `booking_changed:<assignment>`): machine, operator name, operator phone as `+91…`, slot and village. A replacement says whether the machine, operator or time changed.
- Work started by the portal or bot (`work_started:<job>`): operator, start time and start meter.
- Cancelled, payment recorded and dispute resolved: existing messages, now with the booking reference and balance.

Bills go to Telegram as a PDF (`billing/delivery.py`). When a bill is issued (job completion or a damaged tool return), delivery starts after commit in a daemon thread that closes its own database connection, because rendering takes about 1.3 s. It sends the PDF with `sendDocument` (`bill_pdf:<bill id>`). It falls back to a text summary (`bill_summary:<bill id>`) for WhatsApp, a farmer without a Telegram chat, a rendering error (for example Pango missing) or a failed upload. Each bill is sent at most once per kind, and a PDF failure never fails the job or bill. Tests set `billing.delivery.RUN_SYNC` to run it inline.

Breakdown and service-due staff alerts are emailed to `STAFF_ALERT_EMAILS` when SMTP is configured (`EMAIL_HOST` and related settings). Failed or unconfigured delivery is recorded in `NotificationLog`; the office must configure real recipients and mail credentials in the deployment environment. The cron schedule in README is an installation example, not a scheduler installed by the application.

`uv run python manage.py send_due_reminders` handles overdue or soon-due balances and tomorrow's assignments. Money's **Send due reminders now** uses the same rules. Use `--dry-run` to list candidates without sending or creating logs. The daily 08:00 IST cron entry is in README.

### Tool requests

Farmers request a small tool from the bot (`bot/handlers/tool_rental.py`, callbacks `trent:` and `menu:tools` / `menu:mytools`, stateless: each button carries the kind, start offset and days). `operations.ToolRequest` (`REQUESTED → CHECKED_OUT | CANCELLED`) holds the request; one open request per farmer and kind is enforced by a partial unique constraint. `operations/tool_requests.py` has the rules (start within 7 days of today IST, 1–14 days, kind must have tools), the availability count (AVAILABLE tools minus open requests starting today or earlier), and `check_out_request`. Staff see the requests on `/tools/`: **Check out** opens the normal check-out form prefilled (first free tool of the kind, due back on the last rental day, `due_back = start + days - 1`), and saving links the request to the checkout. Requests never create a checkout themselves. Staff can cancel a request, which tells the farmer. Farmer messages (after commit, once each, keys `tool_request:<id>:received|cancelled`, `tool_checkout:<id>:handed_over`, `tool_refund:<refund id>`) are built in `notifications/farmer_updates.py`. A returned tool's late fee and damage are sent by the bill delivery (see Bill PDF), so there is no separate return message.

### Operator portal (`/operator/`)

A phone-first web portal for operators, built on the existing `/operator/api/` JSON endpoints (`operations/operator_api.py`). Operators sign in at `/login/` and land on `/operator/`; every staff page still returns 403 for them, and the portal returns 403 for everyone outside the `Operator` group. An operator login with no active `Operator.user` link sees a "No operator profile linked" message.

- Views: `operations/portal_views.py` (`portal`, `manifest`, `service_worker`), URLs in `operations/portal_urls.py` (namespace `operator`). The page is `templates/operator/portal.html`; it does not use `base.html`.
- Screens (`static/js/operator.js`, English and Hindi, language saved on the device): Today / Upcoming / Active / Completed job tabs with tap-to-call; Start job (meter photo, OCR through `meter-read/` with a confirm-and-edit step, typed fallback); Complete job (end meter, with the end meter photo also read by OCR through `meter-read/` and a confirm-and-edit step, field photo, acres); Share location; Diesel fill; Report breakdown. GPS is sent with start and complete (complete only fills a job that has no start position). The frontend API contract is in `docs/operator-api.md`.
- **Walk field boundary**: on Complete job, `watchPosition` collects fixes (accuracy 25 m or better, 3 m apart), with Stop, Undo, Reset and Add point; the area uses the Chamberlain–Duquette ring formula on the WGS84 radius (`static/js/field-area.js`, pure functions) and fills the editable acres box (m² ÷ 4046.8564224, 2 dp). It needs 3 points.
- **Farmer confirms on the phone**: after a job is completed (or from a completed card still marked Awaiting farmer), the farmer's screen shows the machine, hours, acres and bill. **Yes** takes a signature on a canvas (PNG, required); **No** needs a reason. `POST /operator/api/jobs/<id>/farmer-confirm/` stores the answer once with `confirmed_via=OPERATOR_PHONE` and the signature in `Job.farmer_signature`. A disagreement sets the same `DISPUTED` state the Telegram button sets, so billing flags the bill, and the reason goes into the job notes. The same answer again returns 200 (`replayed`); a different answer returns 409. It is queued offline like the other actions. The Telegram buttons use the same service, so a tap after a phone answer changes nothing.
- **Offline**: `/operator/sw.js` (source `static/js/operator-sw.js`, served by a view so its scope is `/operator/`) caches the portal shell and its static files and serves job lists and machines network-first from the last cached response. `static/js/offline-queue.js` keeps start, complete, diesel, breakdown and location actions in IndexedDB, photos included, each with a client UUID (sent as `X-Client-Action`). They replay in order on the `online` event, on page load, every 30 s and from **Sync now**. A 2xx drops the action; a network error, 5xx or 401/403 keeps it; another 4xx marks it failed under "Needs attention" (Retry or Discard) without blocking the rest. A banner shows "Offline" and "N actions waiting to sync", and each job shows a "Pending sync" badge. Logging out clears the queue and cached lists.
- **Replay safety** (no model change): `start` on an already started job returns the existing job (200, `replayed`); `complete` on a completed job returns the issued bill (200, `replayed`) without notifying the farmer again; `diesel` with the same machine, job, litres, cost and `filled_at` returns the existing fill; `breakdowns` with the same text for the same open breakdown returns it.
- The manifest (`/operator/manifest.webmanifest`, icons in `static/icons/`) is linked from the portal page only.

### Frontend

Server-rendered Django templates, with the Tailwind v4 browser CDN and HTMX 2 loaded from CDNs in `templates/base.html`. There is no JS build step. A UI shell and a Today dashboard are being built in `templates/` and `dashboard/`, so check those files before assuming their structure.

## Roles and what each can do

Both office roles use `/login/`. The `Owner` group and superusers land on `/business/`. The `Admin` group, renamed from `Manager` in `core/migrations/0003_rename_manager_to_admin.py`, lands on Today and uses `is_staff=False`. Owners with `is_staff=True` can use All records. The `Operator` and `Mechanic` groups remain for the Telegram bot, and `Operator.user` links an operator to a login. `Operator` logins land on the operator portal (`/operator/`), which only they can open. Other signed-in users outside the office roles receive a 403 on staff pages.

**Farmer (Telegram bot)**

- **(built)** Link a phone number via `/start` and shared contact card, and switch between Hindi and English (`/language` or Language menu button).
- **(built)** Book equipment step by step (machine type, village/district, bigha or acre area with Devanagari/decimal digits, optional crop note, date window, confirmation summary with estimate) or by sending a Hindi/Hinglish voice note (prefills matched fields and falls back to buttons for anything unclear).
- **(built)** View recent bookings (`My Bookings`) and cancel `REQUESTED` or `QUEUED` bookings with confirmation.
- **(built)** View unpaid bills and the configured UPI ID (`Bills and Payments`, read-only).
- **(built)** Confirm or dispute a completed job and bill from the completion message buttons.
- **(built)** After a combine job, book a straw reaper for the same field in one tap (follow-up offer).
- **(built)** Check the public queue at `/queue/` without signing in.
- **(built)** Rent a tool (`औज़ार किराए पर लें` / `Rent a tool`): pick the kind (with rate and free count), a start day (today to 7 days ahead), 1–14 days (buttons for 1, 2, 3, 5, 7) and confirm. The office hands it over with the deposit. `मेरे औज़ार` / `My tools` lists open requests (with Cancel) and tools with the farmer, with days late and late fee so far.

**Operator (Telegram bot)**

- **(built)** Link a phone number via `/start` and shared contact card, and switch Hindi/English for the session.
- **(built)** See today's assigned jobs (`Today's Jobs`) with farmer phone numbers, villages, machines, and status.
- **(built)** Start a scheduled job (`Start Job`) with an hour-meter photo (AI OCR with confirmation) or typed reading.
- **(built)** Complete an in-progress job (`Complete Job`) with an end meter photo or typed reading and acres covered; this creates the bill and notifies the farmer to confirm or dispute.
- **(built)** Report a machine breakdown (`Report Breakdown`) from Telegram, marking the machine broken.

**Admin (office manager): runs the day**

- **(built)** See Today: today's jobs, machines that need attention, and money to collect.
- **(built)** Take a booking for a farmer (phone, walk-in or missed call), with the field area in bigha or acres saved once in acres. The farmer's details are reused next time.
- **(built)** See the booking queue in fair order and filter it by village, machine, status or dates.
- **(built)** Assign a free machine and operator to a booking, including travel time. Staff pick the slot first; the machine and operator lists then hold only who is free, nearest first (`bookings/assign_options.py`), with road times from OSRM cached in `VillageTravel` and straight-line distance as the fallback. The system refuses double-booking. Re-plan when rain or a breakdown changes things, keeping history.
- **(built)** Cancel a booking, with confirmation.
- **(built)** Missed calls: the webhook at `/calls/missed/` records each ring; Today lists them to call back (Call, Start booking, No answer, Close), and `/bookings/missed-calls/` keeps the history. See Missed calls under Architecture.
- **(built)** After a breakdown, re-plan every affected scheduled booking in one go from the machine page (preview, tick, confirm).
- **(built)** Fetch the latest rain from the Rainfall page, and share the public queue page.
- **(built)** Add and edit farmers and select a `BookingGroup` on a booking. **(built)** Group or sarpanch bookings at the agreed rate: staff add each member's field and assign all open bookings to one machine and operator in one go (`bookings/groups.py`). Only Owners set `agreed_rate`.
- **(built)** See machine status, record a service, report a breakdown and mark a machine fixed.
- **(built)** Check small tools out and in at `/tools/`: check out with the farmer’s deposit, return with a live settlement preview (late days, late fee, damage deduction, refund), record actual partial or full refunds as `billing.ToolDepositRefund` entries at return or later from Tools, send overdue reminders, and mark a damaged tool repaired. A damaged return sends the tool to `REPAIR` and issues the bill.
- **(built)** Record diesel fills against a machine, optionally linked to one of its jobs (machine page, “Record a fill”). Possible diesel loss (see Diesel loss check) shows under Needs attention on Today.
- **(built)** Spare parts at `/machines/spares/`: restock, edit the warn-below level, and see recent use. Parts used on a service log or on a breakdown repair (Mark fixed) are deducted in the same transaction as the record, and a shortfall refuses the whole save. Low stock appears under Needs attention on Today.
- **(built)** Job proof on the booking and bill pages: start, end and field photos (missing files show “No photo on file”) and an OpenStreetMap link when the job has a location.
- **(built)** See bills and record payments by cash, UPI or other method.
- **(built)** Send Hindi confirmations and reminders through the bot.

**Owner: everything Admin can do, plus**

- **(built)** Business overview for today, this week and this season:
  - **(built)** income
  - **(built)** running cost per machine (diesel + service); litres per hour is shown against each machine's diesel norm, with over-norm machines marked
  - **(built)** how busy each machine is (booked hours)
  - **(built)** money owed by village
- **(built)** Tractor loan EMIs: what is due this month and what has been paid.
- **(built)** The 40% subsidy claim status for each machine, moved forward from Business → Loans and subsidy (`DRAFT → SUBMITTED → APPROVED → RECEIVED`, or `SUBMITTED → REJECTED`; never back or skipping).
- **(built)** Record a loan EMI payment from a dialog on Business → Loans and subsidy (`dashboard/business_actions.py`).
- **(built)** Operator pay for their hours in the period (hours × `hourly_pay`, from active assignments' jobs).
- **(built)** Set rates and setup (machine types, rates, districts and bigha factors, villages, operators) in **Settings**, with Django admin at `/admin/` as the advanced fallback.
- **(built)** Add staff logins and choose their role in **Settings → Staff logins**, with Django admin at `/admin/` as the advanced fallback.
- **(built)** Add and deactivate mechanics in **Settings → Mechanics**. A mechanic links Telegram by sharing their phone with the bot and receives breakdown alerts (see Mechanic breakdown alerts).
- **(built)** Add operator portal logins from **Settings → Operators**: on Add or Edit, create a username and password (or link an unlinked Operator login). Owners can reset the password or remove and restore access there; removing access keeps the login. **Settings → Staff logins** shows which operator each Operator login is linked to. Admin and staff accounts are never linked.
- **(built)** Share the numbers with a print-friendly business page using `@media print`. **(built)** CSV export of the period's per-machine figures (**Export CSV** on Business, `/business/export.csv?period=`, formula-looking names are escaped).

| Page / URL | Owner | Admin |
| --- | --- | --- |
| Sign in and log out (`/login/`, `/logout/`) | Yes | Yes |
| Public queue (`/queue/`, no sign-in) | Anyone | Anyone |
| Today (`/`) | Yes | Home |
| Business (`/business/`) | Home | 403 |
| Bookings and actions (`/bookings/`, `bookings`) | Yes | Yes |
| Machines and Farmers (`/machines/`, `/farmers/`, `core`) | Yes | Yes |
| Service, breakdown, diesel and spare-part actions (`/machines/<id>/…`, `/machines/spares/`, `operations`) | Yes | Yes |
| Tools (`/tools/`, `operations`) | Yes | Yes |
| Breakdown re-plan (`/bookings/machines/<id>/re-plan/`) | Yes | Yes |
| Money and payments (`/money/`, `billing`) | Yes | Yes |
| Settings (`/settings/`, `settings`) | Yes | 403 |
| All records (`/admin/`, `admin`) | With `is_staff=True` | Admin sign-in redirect |
| Uploaded media (`/media/`, development only) | Yes | Yes |
| Operator portal (`/operator/`) | 403 | 403 |

## Workflow: one branch and one PR per task

Never commit or push directly to `main`. Every task, however small, goes through its own branch and pull request.

1. Start from an up-to-date main: `git switch main && git pull --ff-only`.
2. Create a branch named `<type>/<short-description>`, where type is `feat`, `fix`, `chore`, `docs`, `test` or `refactor`. Examples: `feat/telegram-booking-flow`, `fix/bill-number-race`.
3. Make focused commits, split by purpose (see Repo conventions).
4. Before opening the PR, run `uv run pytest -q` and `uv run python manage.py makemigrations --check --dry-run`. Both must pass. If you changed models, commit the migration in the same PR.
5. Push the branch: `git push -u origin <branch>`.
6. Open the PR against main: `gh pr create --base main --title "<conventional-commit title>" --body "<what changed, why, and how it was tested>"`.
7. PRs are merged with **squash merge only**, so `main` gets one commit per PR: `gh pr merge <number> --squash --delete-branch --subject "<PR title> (#<number>)" --body ""`. The PR title becomes the commit on main, so keep it a conventional-commit title. Don't merge your own PR unless the person you're working for asks. Don't push to someone else's branch.
8. If main moved on while you worked, rebase your branch on `origin/main`. Force-push only your own feature branch, with `--force-with-lease`, and never `main`.
9. After a squash merge, your local branch is not an ancestor of main any more. Delete it (`git branch -D <branch>`) and start the next task from a fresh `git switch main && git pull --ff-only`. Never build new work on top of an already-merged branch.

Keep PRs small and about one thing. One person's feature area (see Apps and owners) per PR makes reviews and merges painless during the hackathon.

## Repo conventions

- Commit subjects use conventional commits (`feat(app): …`, `fix(app): …`, `chore: …`, `test: …`, `docs: …`). Split commits by purpose. Do not add AI co-author trailers or "Generated with" lines.
- The GitHub repo (`Alwin-Johnson/Agri-Equipment-Rental-Management-System`) uses the SHA-256 git object format (`objectformat = sha256` in `.git/config`). Clone it rather than running `git init` and adding the remote.
- `.env` and `*.pdf` are gitignored. Never commit secrets.
