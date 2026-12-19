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

- `createsuperuser` needs a real TTY. Without one: `DJANGO_SUPERUSER_PASSWORD=... uv run python manage.py createsuperuser --noinput --username ... --email ...`
- The Postgres image mounts its volume at `/var/lib/postgresql`, so moving from the old 17 volume needs `compose down -v` (this deletes the data).
- Tests: `uv run pytest -q`. One test: `uv run pytest tests/test_bookings.py::test_active_assignments_cannot_overlap_on_same_machine`.
- Tests need the Postgres container running. pytest-django creates its own test database, and the exclusion constraints and range fields are Postgres-only, so there is no SQLite fallback.
- Migration check: `uv run python manage.py makemigrations --check --dry-run`
- Settings are read from `.env` by django-environ (`config/settings.py`). Keys in `.env.example`: `DEBUG`, `SECRET_KEY` and `DATABASE_URL` are read by settings today. `TELEGRAM_BOT_TOKEN`, `GEMINI_API_KEY` and `GROQ_API_KEY` are not read yet; they are for the `bot` and `ai` apps.

## Architecture

### Apps and owners

From the README ownership table:
- A owns `core` (districts, villages, farmers, machines, operators) and `bookings`.
- B owns `bot` and `operations`.
- C owns `ai`, `billing`, `notifications` and `dashboard`.

`bot` and `ai` are still skeletons (`apps.py` only, no models).
- `bot` (planned): python-telegram-bot in polling mode, run as a management command.
- `ai` (planned): Gemini free tier with Groq as fallback, for voice note → booking and hour-meter photo → number. Every AI step has a manual fallback.

### Booking lifecycle

`Booking` (bookings) → `Assignment` (bookings; machine + operator + `slot` DateTimeRange) → `Job` (operations; meter readings, acres, farmer confirmation) → `BillLine` → `Bill` (billing).

- A `Booking` can have many assignments, with history retained and at most one active assignment enforced by `one_active_assignment_per_booking`. `Job` is one-to-one with `Assignment`.
- `Booking.Status` has the choices only. No transition rules are enforced in code yet.

### Double-booking is prevented in the database

`Assignment` has two `ExclusionConstraint`s, `no_machine_double_booking` and `no_operator_double_booking`. Each uses `=` on machine or operator and `&&` on `slot`, with `condition is_active=True`. They need the `btree_gist` extension, which `bookings/migrations/0001_initial.py` creates with `BtreeGistExtension()`.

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

### Notifications

Outgoing messages go through `notifications/channels.py`. `Channel` is an ABC with `name` and `send(chat_id_or_phone, text) -> bool`. `TelegramChannel` is a stub that raises `NotImplementedError` until the bot app implements it. Add WhatsApp or SMS as another `Channel` subclass. Log every message in `NotificationLog`.

### Roles

Auth Groups `Owner`, `Manager`, `Operator` and `Mechanic` are created by the data migration `core/migrations/0002_create_auth_groups.py`. `Operator.user` links an operator to a login.

### Frontend

Server-rendered Django templates, with the Tailwind v4 browser CDN and HTMX 2 loaded from CDNs in `templates/base.html`. There is no JS build step. A UI shell and a Today dashboard are being built in `templates/` and `dashboard/`, so check those files before assuming their structure.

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
