# Agri Equipment Rental Management System

**KhetSaathi**: back-office system for a farm-machinery rental business.

Django back office for Dharti Agri Rentals, a farm-machinery rental business near Indore.

## Local setup

Use Python 3.14, uv, and either Podman Compose or Docker Compose.

```sh
podman compose up -d
# Or use: docker compose up -d
cp .env.example .env
uv sync
uv run python manage.py migrate
uv run python manage.py createsuperuser
uv run python manage.py runserver
```

Bill PDFs use WeasyPrint, which needs the Pango system library. Debian/Ubuntu: `sudo apt install libpango-1.0-0 libpangoft2-1.0-0`. Fedora: `sudo dnf install pango`.

PostgreSQL listens on port 5433. The dashboard is at `/` and Django admin is at `/admin/`. Run the test suite with `uv run pytest -q` while PostgreSQL is running.

## Farmer notifications

Set these in `.env`.

| Variable | Value |
| --- | --- |
| `NOTIFY_CHANNEL` | `telegram` by default. Set to `whatsapp` for Meta WhatsApp Cloud API. |
| `TELEGRAM_BOT_TOKEN` | Token for the Telegram bot farmers link their chats with. |
| `BOT_CONVERSATION_TIMEOUT_MINUTES` | Time before an inactive bot conversation expires (default 10 minutes). Restart the bot after changing it. |
| `WHATSAPP_TOKEN` | Meta Cloud API bearer token. |
| `WHATSAPP_PHONE_NUMBER_ID` | Meta phone number ID. |
| `WHATSAPP_TEMPLATES` | Comma-separated mappings, for example `bill_reminder=dharti_bill_reminder,job_tomorrow=dharti_job_tomorrow`. |
| `UPI_VPA` | Optional UPI ID to include in the bill reminder. |

For WhatsApp business-initiated messages outside the 24-hour window, approve Hindi (`hi`) templates with one positional body parameter for the complete rendered message. Include fixed text before and after the parameter in the approved body. Map the template names to `booking_confirmed`, `booking_changed`, `booking_cancelled`, `bill_reminder`, `job_tomorrow` and `job_completed`. An unmapped message uses the Cloud API text format.

Preview due reminders with `uv run python manage.py send_due_reminders --dry-run`. Run the command without `--dry-run` to send, or use **Send due reminders now** on Money. It selects unpaid balances due within two days or overdue when there has been no reminder attempt or WhatsApp handoff in three days, and active assignments starting tomorrow in IST when there has been no reminder attempt for that assignment.

For daily runs at 08:00 IST, use an IST cron schedule and replace the path with the checkout on the server.

```cron
CRON_TZ=Asia/Kolkata
0 8 * * * cd /path/to/KhetSaathi && uv run python manage.py send_due_reminders
30 7 * * * cd /path/to/KhetSaathi && uv run python manage.py fetch_rainfall
```

The repository documents the daily schedule but does not install it on a server. Staff email alerts for breakdowns and service due follow-up require `STAFF_ALERT_EMAILS` and working SMTP settings; without them, attempts are recorded as `NO_CHANNEL` in notification logs.

The Rainfall page (`/bookings/rain/`, staff only) lists each village's season rain and lets staff record a manual reading. Manual readings are never overwritten by `fetch_rainfall`. The same page has a **Fetch latest rain** button that runs the same fetch on demand. The public queue is at `/queue/` (no sign-in).

Rainfall changes can requeue future rain-dependent assignments or schedule eligible waiting bookings. Operator leave is managed on the operator's Settings page; an existing assignment must be re-planned before overlapping leave can be recorded. Machine types can require a companion machine type, and the scheduler reserves both for the same job. Fresh demo data links seed drills to tractors.

The Schedule next in queue page (`/bookings/schedule-next/`, staff only) proposes the next booking's machine, operator and slot, with travel from the machine's previous job or base village; it only proposes, and a person confirms through the normal assign form.

The public `/queue/` page shows each open booking's place, rainfall readiness and a plain-language waiting reason. A time is shown as confirmed only when an active assignment exists. For the first eligible request in an equipment queue, the scheduling service may show an available slot; it remains tentative until staff confirm it. Other unassigned rows show the farmer's requested dates, not an arrival promise. No operator names, farmer phone numbers, private notes or bill amounts are exposed.

The staff rainfall page shows each village's recorded season total against the sowing threshold and the number of open unassigned bookings still blocked by rain. Manual and fetched rain updates report booking references that were actually scheduled or returned to the queue; the fetch reconsiders each village once after saving its readings.

Owners can read `GET /business/attention.json` for one JSON response with overdue maintenance, broken machines, delayed bookings, overdue tools, outstanding payment totals and unresolved disputes. It requires an Owner login; each actionable item includes a staff page URL. Delayed means an unassigned request passed its preferred end date, or a scheduled slot ended without a job starting.

## Book from Telegram

1. Set `TELEGRAM_BOT_TOKEN` in `.env` and start the bot with `uv run python manage.py run_telegram_bot`.
2. Send `/start` in a private Telegram chat, optionally pick **English** or **हिन्दी** (or use `/language`), and tap **Share my phone number** to link a farmer or operator record.
3. **Farmer — button booking:** Tap **Book Equipment** (`उपकरण बुक करें`) and step through machine type, village (or switch district), area unit (`बीघा / Bigha` or `एकड़ / Acre`), field area (supports `2.5`, `2,5`, and Devanagari digits `०-९`), optional crop (`छोड़ें / Skip`), preferred dates (or `DD-MM` / `DD/MM`), and confirm.
4. **Farmer — voice booking:** Send a Hindi/Hinglish voice note outside another conversation; matched fields (machine, village, area, dates) are prefilled via `ai.ai.voice_to_booking` and the bot asks only for missing steps before confirming. If AI is unavailable, it falls back to the button flow.
5. **Farmer — bookings, bills, job confirmation:** Use **My Bookings** (`मेरी बुकिंग`) to check status and cancel open `REQUESTED`/`QUEUED` bookings, or **Bills and Payments** (`बिल और भुगतान`) to view unpaid balances and `UPI_VPA`. When a job finishes, tap **Confirm** (`सही है`) or **Dispute** (`गलत है`).
6. **Operator — field jobs & breakdowns:** Link an operator phone to use **Today's Jobs** (`आज के काम`), **Start Job** (`काम शुरू करें`) with a meter photo or typed reading, **Complete Job** (`काम पूरा करें`) to enter end meter + acres (automatically creating an issued bill and messaging the farmer), and **Report Breakdown** (`खराबी रिपोर्ट करें`).

Owners can edit voice recognition aliases for individual machine types and villages in Settings, entering one alternative name per line. **Settings → Telegram booking limits** controls maximum area, advance days and date window for new Telegram bookings (defaults: 200 acres, 60 days and 14 days respectively).

## Missed calls

Set `MISSED_CALL_TOKEN` in `.env` to a long random value, then point the provider's missed-call number at `https://<your-host>/calls/missed/` with the token in the `X-KhetSaathi-Token` header or as `?token=`. The caller number is read from `From`, `CallFrom`, `caller` or `phone`. With the setting empty the endpoint answers 503. Without a provider, `uv run python manage.py simulate_missed_call <phone>` records a call for a demo. The calls show on Today under **Missed calls to call back**, and the history is at `/bookings/missed-calls/`.

## Pages

Anonymous visitors see the farmer landing page at `/` (call, Telegram and rates; set `BUSINESS_PHONE` and `TELEGRAM_BOT_USERNAME` in `.env`). Signed-in staff get Today at `/`, with Bookings at `/bookings/`, Booking groups (sarpanch and village groups at the agreed rate) at `/bookings/groups/`, Machines at `/machines/`, Farmers at `/farmers/` and Money at `/money/`. Owners also have Business at `/business/` and Settings at `/settings/` (with Django admin available as an advanced fallback when their account has staff status).

## Logins and roles

Owners and office staff sign in at `/login/`. Owners land on Business and Admins land on Today. An owner adds real staff in **Settings → Staff logins**, assigns their role (`Owner`, `Admin`, `Operator` or `Mechanic`), and the app sets staff status automatically (Owners get `is_staff=True` so they can use Django admin at `/admin/`; others get `is_staff=False`).

### What each role means

| Role | Who it is | Signs in to | Can do | Can't do |
| --- | --- | --- | --- | --- |
| **Owner** | The owner of Dharti Agri Rentals | The web app; lands on Business | Everything an Admin can do, plus: the Business page (income, running cost and net per machine, how busy each machine is, money owed by village); loan EMIs; subsidy claims; operator pay; print the numbers; set rates, villages, bigha factors and operators and manage staff logins in Settings (Django admin at `/admin/` stays as the advanced fallback) | n/a |
| **Admin** | The office manager who runs the day | The web app; lands on Today | Take bookings; work the queue; assign and re-plan machines and operators; add farmers; record service and breakdowns; record payments | See the Business page or business numbers; open Settings or raw records (Django admin) |
| **Operator** | A tractor or harvester driver | The operator web portal at `/operator/` (works offline, installable on a phone) and the Telegram bot | See today's, upcoming, active and completed jobs; start and complete jobs with meter photos, field photo and acres (or walk the field boundary to measure acres); share GPS location; record diesel fills; report breakdowns; take the farmer's confirmation on the phone (signature or reason). Actions taken offline are saved on the phone and synced when the network returns | Use the office pages (gets a 403) |
| **Mechanic** | Keeps the machines running | The Telegram bot (share your phone number, which the office adds in Settings → Mechanics) | Get breakdown alerts with the machine, place, problem and engine hours; tap **On my way** to claim it (the first tap counts) | Use the web app |
| **Superuser** | Whoever set up the system (created with `createsuperuser`) | The web app and Django admin | Everything; counts as an Owner | n/a |

Roles are Django groups (`Owner`, `Admin`, `Operator`, `Mechanic`), and the app checks them on the server for every page, so hiding a menu item is never the only protection. To change someone's role, an Owner opens **Settings → Staff logins** and updates their role.

Run `uv run python manage.py seed_demo` to create the demo logins. Set `DEMO_PASSWORD` in `.env` to override the default password `demo1234`. Pass `--reset-passwords` to change existing demo logins.

| Username | Role | Password | Lands on |
| --- | --- | --- | --- |
| `owner` | Owner | `demo1234` | `/business/` |
| `office` | Admin (office manager) | `demo1234` | `/` (Today) |
| `operator` | Operator | `demo1234` | `/operator/` |

Create your own superuser with `uv run python manage.py createsuperuser`; it counts as Owner and has full Django admin.

These are for local development and demos only. On any deployed copy, set `DEMO_PASSWORD` to a strong value (`seed_demo` refuses the default when `DEBUG=False`). API keys go in `.env` only and are never committed.

The seed command also populates demo records. Running it again skips existing demo rentals. Use `--reset` only on a demo database. It deletes all business records in the app tables and reseeds them. User accounts and groups are preserved.

The operator frontend's session, CSRF, routes, request fields, response shapes and error behavior are documented in [docs/operator-api.md](docs/operator-api.md).

## Apps and ownership

| App | Owner | Purpose |
| --- | --- | --- |
| `core` | A | Districts, villages, farmers, machines, and operators |
| `bookings` | A | Rental requests, scheduling, and rainfall |
| `bot` | B | Telegram bot integration |
| `operations` | B | Field work, maintenance, spare parts, and tool rentals |
| `ai` | C | AI integrations |
| `billing` | C | Bills, payments, loans, and subsidies |
| `notifications` | C | Notification records and channel interface |
| `dashboard` | C | Today dashboard and owner business reporting |

## Models

| App | Model | Description |
| --- | --- | --- |
| `core` | `District` | Stores the local bigha-to-acre conversion factor. |
| `core` | `Village` | Identifies a village within a district and stores optional coordinates. |
| `core` | `Farmer` | Stores farmer contact details, language preference, and sarpanch status. |
| `core` | `MachineType` | Defines the billing unit, rate, rain requirement, and service interval. |
| `core` | `Machine` | Tracks an individual machine, its status, and its hour meter. |
| `core` | `Operator` | Stores operator contact details, pay, and machine qualifications. |
| `bookings` | `BookingGroup` | Groups rental requests coordinated by a sarpanch, with an optional agreed rate. |
| `bookings` | `Booking` | Records a farmer’s rental request, field area, preferred dates, and queue status. |
| `bookings` | `Assignment` | Reserves a machine and operator for one booking in a time slot. |
| `bookings` | `RainfallReading` | Records a village’s daily rainfall and the source of the reading. |
| `operations` | `Job` | Records work done under an assignment, with meter readings, photos, and farmer confirmation. |
| `operations` | `DieselFill` | Records fuel volume and cost for a machine, optionally linked to a job. |
| `operations` | `ServiceLog` | Records machine service dates, hour-meter readings, and costs. |
| `operations` | `Breakdown` | Tracks a machine fault from report to resolution. |
| `operations` | `SparePart` | Tracks a part’s stock and minimum quantity. |
| `operations` | `Tool` | Tracks a small rental tool, its daily rate, deposit, and availability. |
| `operations` | `ToolCheckout` | Tracks a tool rental, its return date and condition, and deposit adjustments. |
| `billing` | `Bill` | Records a farmer’s numbered bill, due date, and outstanding balance. |
| `billing` | `BillLine` | Records a charge with its quantity, unit, rate, and optional work reference. |
| `billing` | `Payment` | Records payment against a bill, including method and reference. |
| `billing` | `ToolDepositRefund` | Records each actual tool-deposit refund, including amount, method, time, and reference. Remaining balances can be refunded later from Tools. |
| `billing` | `Loan` | Records machinery financing terms and the monthly instalment. |
| `billing` | `LoanPayment` | Records a payment against a machinery loan. |
| `billing` | `SubsidyClaim` | Tracks a machine’s subsidy claim, amount, status, and dates. |
| `notifications` | `NotificationLog` | Records notification content, recipient, channel, and delivery status. |

## Database schema

The database is PostgreSQL 18, managed by Django migrations. This diagram mirrors the models, so update it whenever the models change.

```mermaid
erDiagram
    District {
        bigint id PK
        string name UK
        decimal bigha_to_acre
    }
    Village {
        bigint id PK
        string name "unique per district"
        bigint district_id FK
        decimal lat
        decimal lng
    }
    Farmer {
        bigint id PK
        string name
        string phone UK
        bigint village_id FK
        bigint telegram_chat_id UK
        string preferred_language
        bool is_sarpanch
        datetime created_at
    }
    MachineType {
        bigint id PK
        string name
        string code UK
        string billing_unit
        decimal rate
        bool needs_rain_to_open
        decimal service_interval_hours
    }
    Machine {
        bigint id PK
        string name
        string registration_no
        bigint machine_type_id FK
        string status
        decimal engine_hours
        decimal last_service_engine_hours
        datetime created_at
    }
    Operator {
        bigint id PK
        bigint user_id FK, UK
        string name
        string phone UK
        bigint telegram_chat_id UK
        decimal hourly_pay
        bool is_active
        datetime created_at
    }
    BookingGroup {
        bigint id PK
        bigint sarpanch_id FK
        bigint village_id FK
        decimal agreed_rate
        text notes
        datetime created_at
    }
    Booking {
        bigint id PK
        bigint farmer_id FK
        bigint machine_type_id FK
        bigint village_id FK
        bigint group_id FK
        decimal area_value
        string area_unit
        decimal area_acres "derived in save()"
        decimal field_lat
        decimal field_lng
        date preferred_from
        date preferred_to
        bool requires_rain
        string status
        string source
        text raw_message
        text notes
        datetime created_at
        datetime updated_at
    }
    Assignment {
        bigint id PK
        bigint booking_id FK
        bigint machine_id FK
        bigint operator_id FK
        tstzrange slot
        int travel_minutes
        bool is_active
        datetime created_at
    }
    RainfallReading {
        bigint id PK
        bigint village_id FK
        date date
        decimal mm
        string source
    }
    Job {
        bigint id PK
        bigint assignment_id FK, UK
        datetime started_at
        datetime ended_at
        decimal start_hour_meter
        decimal end_hour_meter
        image start_photo
        image end_photo
        decimal acres_covered
        decimal lat
        decimal lng
        string farmer_confirmation
        datetime confirmed_at
        text notes
        datetime created_at
    }
    DieselFill {
        bigint id PK
        bigint machine_id FK
        bigint job_id FK
        decimal litres
        decimal cost
        datetime filled_at
        datetime created_at
    }
    ServiceLog {
        bigint id PK
        bigint machine_id FK
        date done_on
        decimal engine_hours_at_service
        decimal cost
        text notes
    }
    Breakdown {
        bigint id PK
        bigint machine_id FK
        bigint reported_by_id FK
        datetime reported_at
        text description
        datetime resolved_at
    }
    SparePart {
        bigint id PK
        string name UK
        int stock_qty
        int min_qty
    }
    Tool {
        bigint id PK
        string name
        string kind
        decimal daily_rate
        decimal deposit
        string status
        datetime created_at
    }
    ToolCheckout {
        bigint id PK
        bigint tool_id FK
        bigint farmer_id FK
        datetime checked_out_at
        date due_back
        datetime returned_at
        text condition_out
        text condition_in
        decimal deposit_collected
        decimal late_fee
        decimal damage_deduction
        decimal deposit_refunded
    }
    Bill {
        bigint id PK
        bigint farmer_id FK
        string number UK "KS-YYYY-NNNNN, set in save()"
        date issued_on
        date due_date
        bool pay_after_mandi
        string status
        datetime created_at
    }
    BillLine {
        bigint id PK
        bigint bill_id FK
        bigint job_id FK
        bigint tool_checkout_id FK
        string description
        decimal quantity
        string unit
        decimal rate
        decimal amount "derived in save()"
    }
    Payment {
        bigint id PK
        bigint bill_id FK
        decimal amount
        string method
        datetime paid_at
        string reference
        datetime created_at
    }
    Loan {
        bigint id PK
        bigint machine_id FK
        string lender
        decimal principal
        decimal emi_amount
        int emi_day_of_month
        date start_date
        int tenure_months
    }
    LoanPayment {
        bigint id PK
        bigint loan_id FK
        date paid_on
        decimal amount
    }
    SubsidyClaim {
        bigint id PK
        bigint machine_id FK
        string scheme
        decimal percent
        decimal amount_claimed
        string status
        date submitted_on
        date received_on
        datetime created_at
    }
    NotificationLog {
        bigint id PK
        bigint farmer_id FK
        bigint operator_id FK
        string channel
        string template_key
        text text
        string status
        text error
        datetime sent_at
        datetime created_at
    }
    User {
        bigint id PK
    }

    District ||--o{ Village : "has"
    Village ||--o{ Farmer : "lives in"
    MachineType ||--o{ Machine : "is of type"
    User |o--o| Operator : "logs in as"
    MachineType }o--o{ Operator : "can operate"
    Farmer ||--o{ BookingGroup : "is sarpanch for"
    Village ||--o{ BookingGroup : "hosts"
    Farmer ||--o{ Booking : "requests"
    MachineType ||--o{ Booking : "requested as"
    Village ||--o{ Booking : "located in"
    BookingGroup |o--o{ Booking : "groups"
    Booking ||--o{ Assignment : "is assigned as"
    Machine ||--o{ Assignment : "runs"
    Operator ||--o{ Assignment : "works"
    Village ||--o{ RainfallReading : "records"
    Assignment ||--o| Job : "is recorded as"
    Machine ||--o{ DieselFill : "is fuelled by"
    Job |o--o{ DieselFill : "fuels"
    Machine ||--o{ ServiceLog : "is serviced by"
    Machine ||--o{ Breakdown : "has"
    Operator |o--o{ Breakdown : "reports"
    Tool ||--o{ ToolCheckout : "is checked out as"
    Farmer ||--o{ ToolCheckout : "borrows"
    Farmer ||--o{ Bill : "is billed"
    Bill ||--o{ BillLine : "has lines"
    Job |o--o{ BillLine : "is billed in"
    ToolCheckout |o--o{ BillLine : "is billed in"
    Bill ||--o{ Payment : "is paid by"
    Machine ||--o{ Loan : "is financed by"
    Loan ||--o{ LoanPayment : "is paid by"
    Machine ||--o{ SubsidyClaim : "is claimed for"
    Farmer |o--o{ NotificationLog : "receives"
    Operator |o--o{ NotificationLog : "receives"
```

### Key constraints

- `one_active_assignment_per_booking` allows a booking to retain assignment history with at most one active assignment.

- `Assignment` has two exclusion constraints, both with `condition is_active = true` and a GiST index. They need the `btree_gist` extension, created by `bookings/migrations/0001_initial.py`:
  - `no_machine_double_booking` blocks two active assignments for the same `machine` whose `slot` ranges overlap.
  - `no_operator_double_booking` blocks two active assignments for the same `operator` whose `slot` ranges overlap.
- Unique constraints:
  - `District.name`, `MachineType.code`, `SparePart.name` and `Bill.number` are unique on their own.
  - `Farmer.phone`, `Farmer.telegram_chat_id`, `Operator.phone` and `Operator.telegram_chat_id` are unique on their own.
  - `Operator.user` is one-to-one.
  - `Village` has `(name, district)` unique (`unique_village_in_district`).
  - `RainfallReading` has `(village, date)` unique (`unique_rainfall_per_village_date`).
- Derived fields are filled in `save()`:
  - `Booking.area_acres`: bigha is multiplied by `village.district.bigha_to_acre`, then rounded to 0.01 (half up). Acres are kept as entered.
  - `BillLine.amount`: quantity × rate, rounded to 0.01 (half up).
  - `Bill.number`: `KS-<issue year>-<5 digits>`, numbered per issue year. `save()` takes the advisory lock `pg_advisory_xact_lock(hashtext('khetsaathi.bill.number'), year)` before allocating a number. Existing numbers are not changed.
