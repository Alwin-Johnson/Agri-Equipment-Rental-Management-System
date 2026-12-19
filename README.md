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

PostgreSQL listens on port 5433. The dashboard is at `/` and Django admin is at `/admin/`. Run the test suite with `uv run pytest -q` while PostgreSQL is running.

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
| `dashboard` | C | Dashboard placeholder and ORM counts |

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
| `billing` | `Loan` | Records machinery financing terms and the monthly instalment. |
| `billing` | `LoanPayment` | Records a payment against a machinery loan. |
| `billing` | `SubsidyClaim` | Tracks a machine’s subsidy claim, amount, status, and dates. |
| `notifications` | `NotificationLog` | Records notification content, recipient, channel, and delivery status. |
