# ZIVARA backend

Django REST API and management commands for ZIVARA. The backend uses
PostgreSQL; do not replace PostgreSQL with SQLite for regression testing.

## Structure

`config/` contains Django settings, URL routing, WSGI and public/private media
storage. Domain apps include `accounts`, `categories`, `products`, `cart`,
`wishlist`, `orders`, `payments`, `promotions`, `wallet`, `referrals`, `shipping`
and `adminpanel`. Each app owns its models, serializers, views, URLs and tests.
Financial and inventory operations use service modules and ledger records; keep
gateway calls mocked in tests.

## Setup (PowerShell)

```powershell
cd backend
py -3.14 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
Copy-Item .env.example .env
```

Edit the local `.env` using values from a secure local source. Configure a
dedicated PostgreSQL database and least-privilege role. The example file uses
placeholders only. Do not commit `.env` or include it in a support archive.

Before applying a local migration, inspect it and confirm the database target:

```powershell
python manage.py check
python manage.py showmigrations
python manage.py migrate --plan
```

Then, only for the intended local database, `python manage.py migrate`. Start
development with `python manage.py runserver`.

## Environment configuration

See `.env.example` for variable names. Configuration covers Django secret and
debug mode; PostgreSQL; email; Google OAuth client ID; Razorpay credentials and
webhook secret; Shippo test token/provider mode; Cloudinary credentials and
public/private feature flags; trusted proxy CIDRs; OTP exhaustion cooldown; and
feature flags for online wallet return refunds and referral auto-credit.
Production has additional required values including explicit `ALLOWED_HOSTS`,
HTTPS `CORS_ALLOWED_ORIGINS` and `CSRF_TRUSTED_ORIGINS`, database TLS mode and
HSTS duration, documented in `deploy/backend.env.example`. Keep provider
secrets on the server. Never put a secret into a frontend `VITE_` variable.

## API overview

The project URL config mounts `/api/accounts/`, `/api/adminpanel/`,
`/api/categories/`, `/api/products/`, `/api/cart/`, `/api/wishlist/`,
`/api/orders/`, `/api/payments/`, `/api/promotions/`, `/api/shipping/`,
`/api/wallet/` and `/api/referrals/`. Django's built-in admin is `/django-admin/`.
For exact endpoint methods and schemas, inspect the relevant app `urls.py`,
serializers and tests. Public local media serving is restricted to public
product/category paths; private legacy media is denied at the URL layer.

## Important workflows

- Registration and recovery use OTP verification, expiry, persisted attempt
  limits and request throttling. Google ID tokens are verified server-side.
- Checkout amounts and coupon/shipping eligibility are calculated by the
  backend. Razorpay payment capture requires verified gateway evidence; signed
  webhooks reconcile payment and refund events idempotently.
- Stock source of truth is the product variant with stock movement history.
  Reservations, deductions and restoration are transactional.
- Returns proceed through eligibility, inspection and refund allocation.
  Wallet and gateway refund portions are tracked independently when applicable.
- Shipment tracking uses Shippo test mode. No real shipment/label is part of
  test verification.

## Tests and checks

Run from `backend` in an environment with PostgreSQL reachable and test DB
creation privileges:

```powershell
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test
python -m pip check
```

External payment, shipping, mail and media calls must be mocked in automated
tests. For interrupted test setup, inspect PostgreSQL sessions and the exact
test DB owner before cleanup; never force-drop a database or terminate unrelated
sessions.

## Deployment and recovery

The project’s primary current topology is same-domain EC2/Nginx: Nginx serves
the built SPA and proxies API/admin traffic to Gunicorn. The root
`deploy/nginx/zivara.conf.template` and `deploy/systemd/zivara.service` match
that topology. `backend/deploy/` contains an alternate backend-only template
for a separately hosted frontend; do not mix paths or templates. Read
`../deploy/PRODUCTION.md` before an approved release.

Use encrypted restricted PostgreSQL backups plus release and media backups.
Keep migration manifests and private-media references out of Git. Verify a
restore in an isolated database before relying on it. A normal code rollback
does not reverse financial data or automatically reverse migrations. Production
restore, migration execution, provider changes and service restarts need an
approved maintenance window.
