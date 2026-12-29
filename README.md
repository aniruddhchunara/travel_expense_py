# TravelExpense

**TravelExpense** is a multi-currency group travel expense web application built with **FastAPI**, **SQLAlchemy 2.0**, **Alembic**, **Jinja2**, and **HTMX**. It helps groups track shared trip expenses, split costs fairly, attach receipts (with optional Gemini OCR auto-fill), simplify debts, and settle up in INR (with UPI deep links) or any other base currency.

## Key Features

- **Trips & Role-Based Access**: Owner / Editor / Viewer roles, owner-only trip editing & deletion, member role management, force-remove & equal re-split, and signed shareable invite links (with QR code & optional email delivery).
- **Multi-Currency Expense Ledger**: Equal, exact, and percentage splits; optional expense notes; idempotent creates; inline editing & deletion with live HTMX KPI and settlement refreshes; search/filter bar; expense date picker; live FX lookup (Frankfurter `.dev` with `open.er-api.com` fallback for currencies like `AED`, 15-minute cache, and manual fallback).
- **Budget Tracking & Alerts**: Real-time progress bar with 85% warning and 100% over-budget alerts.
- **Balances, Settlements & Spend Reports**: Debt simplification, settlement undo, INR `upi://pay` links, trip spending story banner, cumulative spend vs budget SVG chart, paid vs fair share comparison, interactive category donut chart, daily spend bar chart, printable/PDF trip summary, and Excel-ready UTF-8 CSV export (with `Note` column).
- **Receipts & OCR Auto-Fill**: Per-trip receipt gallery (lightbox + PDF bills, delete support), member avatars, profile settings, optional **UPI ID**, and optional **Gemini Vision** receipt scanning.
- **Monochrome Black & White Theme & PWA**: Dark/Light mode persisted in DB (`users.theme`) and `rl_theme` cookie, official transparent PNG logo, quick `/trips` theme toggle, and installable PWA (`manifest.json` + `sw.js`).
- **Auth, Security & Admin Control Plane**: `itsdangerous` signed session/invite/reset tokens, password reset flow with `smtplib` (`STARTTLS` + `SMTP_SSL`), rate limiting, branded `401`/`403`/`404`/`500` HTML pages, and a privacy-minimal Super Admin `/admin` dashboard with analytics, system health, site banner, audit logs, and optional TOTP 2FA.

## Tech Stack

- **Backend**: FastAPI, SQLAlchemy 2.0, Alembic, Pydantic Settings, HTTPX, `itsdangerous`, `smtplib`
- **Frontend**: Jinja2 templates, HTMX, pure CSS (`frontend/static/theme.css`) + zero-dependency SVG charts + PWA
- **Database**: SQLite (default local) or PostgreSQL (production / Docker profile)
- **Tests**: Pytest (**68** tests, 0 warnings)

## Project Structure

```text
travel_expense_py/
├── backend/               # Python FastAPI server
│   ├── config.py          # Settings & production SECRET_KEY validation
│   ├── database.py        # SQLAlchemy engine (auto-normalizes postgres://)
│   ├── deps.py            # Super Admin RBAC dependency guards
│   ├── models.py          # User, Trip, TripMember, Expense, Settlement, Receipt, SiteSetting, AdminAuditLog
│   ├── main.py            # FastAPI app, PWA routes, error handlers, intro page
│   ├── core/              # banner, rate_limit, security, telemetry, totp
│   ├── routes/            # account, admin, auth, expenses, fx, receipts, settlements, trips
│   └── services/          # email, fx, ledger, money, ocr, settler, splitter, storage
├── frontend/              # UI templates & static assets
│   ├── static/            # theme.css, theme.js, logo.png, favicon.png, apple-touch-icon.png, manifest.json, sw.js, wonders/
│   └── templates/         # Jinja2 views, admin/dashboard.html, partials/
├── alembic/               # Database migrations (head: f3b9d1e42a08)
├── scripts/               # seed_super_admin.py
├── tests/                 # Pytest suite (68 tests)
├── .github/workflows/     # CI workflow
├── Dockerfile             # Copies alembic, backend, frontend, and scripts
├── docker-compose.yml     # Default SQLite + optional postgres profile
├── .env.example
├── pytest.ini
└── requirements.txt
```

## Local Setup

### 1. Create a virtual environment & install dependencies

**Windows (PowerShell):**
```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

**macOS / Linux:**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. Configure environment

Copy `.env.example` to `.env`:
```powershell
Copy-Item .env.example .env
```

### 3. Run database migrations & start the server

```powershell
alembic upgrade head
uvicorn backend.main:app --reload
```

Open `http://127.0.0.1:8000` in your browser.

To test **shareable invite links on other devices** on the same Wi-Fi, bind to all interfaces:
```powershell
uvicorn backend.main:app --reload --host 0.0.0.0 --port 8000
```
If `PUBLIC_BASE_URL` is unset, invite links automatically replace `127.0.0.1` / `localhost` with your machine's LAN IP.

## Environment Variables

| Variable | Default | Description |
| --- | --- | --- |
| `APP_NAME` | `TravelExpense` | App title shown in FastAPI / `/health`. |
| `APP_ENV` | `dev` | Set to `prod` or `production` to enforce strict `SECRET_KEY` validation and `Secure` cookies. |
| `DATABASE_URL` | `sqlite:///./travel_ledger.db` | SQLite or PostgreSQL URL (`postgres://` is automatically rewritten to `postgresql://`). |
| `DEFAULT_BASE_CURRENCY` | `INR` | Default 3-letter ISO currency code. |
| `FX_API_TIMEOUT_SECONDS` | `5` | Timeout for live FX lookups. |
| `SECRET_KEY` | `change-me-in-production` | Required to be strong (32+ chars) when `APP_ENV` is `prod`/`production`. |
| `UPLOAD_DIR` | `./uploads` | Local directory for receipts and profile avatars. |
| `PUBLIC_BASE_URL` | *(unset)* | Public origin (e.g. `https://travelexpense.example.com`) used for invite links, reset links & QR codes. |
| `GEMINI_API_KEY` | *(unset)* | Optional Gemini API key for Receipt OCR / Auto-fill. |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model used for receipt scanning. |
| `SMTP_HOST` | *(unset)* | Optional SMTP server (e.g. `smtp.gmail.com`) for password reset & invite emails. |
| `SMTP_PORT` | `587` | `587` for `STARTTLS`, or `465` for implicit `SMTP_SSL`. |
| `SMTP_USER` / `SMTP_PASSWORD` | *(unset)* | SMTP login credentials (use a Gmail App Password for Gmail). |
| `SMTP_FROM` | *(unset)* | Sender address (defaults to `SMTP_USER`). |
| `SMTP_USE_TLS` | `true` | Enable `STARTTLS` when not using port `465`. |

Generate a production `SECRET_KEY`:
```bash
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

## Running Tests & Migrations

```powershell
# Run full test suite
.\.venv\Scripts\pytest.exe -v

# Check current migration status
.\.venv\Scripts\alembic.exe current

# Upgrade to latest migration
.\.venv\Scripts\alembic.exe upgrade head
```

## Docker Deployment

### Default (SQLite with persistent volumes)
```bash
docker compose up --build -d
```
The container automatically runs `alembic upgrade head` before starting `uvicorn` on port `8000` (or `$PORT`) and exposes `/health` for health checks.

### With PostgreSQL (`postgres` profile)
Set `DATABASE_URL=postgresql://travelexpense:travelexpense@db:5432/travelexpense` in `.env`, then run:
```bash
docker compose --profile postgres up --build -d
```

## Main Routes

| Route | Description |
| --- | --- |
| `GET /` | Intro landing page with rotating Seven Wonders backdrop |
| `GET /health` | Service health check |
| `GET /manifest.json`, `GET /sw.js` | PWA web manifest and service worker |
| `GET/POST /auth/login`, `/auth/register`, `/auth/logout` | Authentication & optional TOTP 2FA |
| `GET/POST /auth/forgot`, `/auth/reset/{token}` | Password reset flow |
| `GET/POST /account`, `/account/theme`, `/account/avatar` | Profile, UPI ID, Dark/Light theme, avatar, password & delete account |
| `GET/POST /trips` | Trip portfolio dashboard & create trip |
| `GET /trips/{id}` | Expense ledger, quick add, OCR scan, search/filter, inline edit, budget bar & invite/email link |
| `GET /trips/{id}/balances` | Balances, simplified settlements, undo & UPI links |
| `GET /trips/{id}/reports` | Trip spending story, cumulative chart, paid vs share, donut & daily spend charts |
| `GET /trips/{id}/receipts` | Per-trip receipt gallery (lightbox + PDF bills + delete) |
| `GET /trips/{id}/summary` | Printable / Save-as-PDF trip summary |
| `GET /trips/{id}/export.csv` | Excel-ready UTF-8 CSV ledger export (includes `Note`) |
| `GET/POST /trips/join/{token}` | Signed shareable trip invite page |
| `GET /api/fx` | Live FX rate lookup endpoint |
| `GET /admin` | Private Super Admin control plane (RBAC + audit logs) |
