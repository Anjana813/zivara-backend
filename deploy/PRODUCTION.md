# ZIVARA Ubuntu deployment preparation

These are templates, not an installed deployment. Select a domain, certificate issuer,
Ubuntu/Python version, PostgreSQL service, storage and monitoring before rollout.
Examples assume a single host at `/srv/zivara-backend`, Nginx terminating TLS on that host,
and a dedicated unprivileged `zivara` service account. Adapt paths and permissions
to the actual environment. Never expose Gunicorn or PostgreSQL directly to the internet.

## Prepare

1. Provision a supported Ubuntu system, Python compatible with requirements,
   Node compatible with Vite, Nginx, PostgreSQL client tools and a least-privilege
   database role. Install security updates and configure firewall access for HTTPS
   and restricted administration. Keep the database private.
2. Transfer a reviewed release without `.env`, local media journals, virtual
   environments or secrets. Preserve required legacy media separately in protected
   storage. Create `/etc/zivara/backend.env` from the template using a secret
   manager. Restrict it to root and the service account. Set explicit allowed hosts
   and HTTPS origins. The production module requires environment variables and
   rejects debug mode, insecure database TLS modes and live payment/shipping keys.
   Use a unique random Django secret. Configure PostgreSQL certificate verification
   and its CA for `DB_SSLMODE=verify-full`.
3. Configure a valid TLS certificate and renewal. Replace `__DOMAIN__` and paths
   in the Nginx template. Only the public products and categories directories may
   be served directly. Never alias the entire media root. Keep profile photos and
   return evidence behind the authenticated Django endpoints. Restrict filesystem
   access and maintain the public/private separation on all storage layers.
   This backend-only host serves /api/* and /django-admin/* through
   Gunicorn, /static/* from collectstatic, and only legacy public product
   and category media directly. React routes are served by Vercel.
   The default request limit is 8 MiB. Product image batches allow 42 MiB
   and return submissions 28 MiB. Django retains per-image validation.
   Check upstream proxy limits as well.

Use /srv/zivara-backend as the standalone repository root. Create its
venv with python3 -m venv venv, install requirements.txt, and use the
systemd unit in deploy/systemd. The Nginx template is backend-only.
Set ALLOWED_HOSTS to the API hostname; CORS_ALLOWED_ORIGINS and
CSRF_TRUSTED_ORIGINS must contain the exact HTTPS frontend origin
(comma-separated for additional approved origins). Set the frontend
VITE_BACKEND_URL to the API HTTPS origin. Do not use wildcard origins.
Keep /etc/zivara/backend.env outside Git with restricted permissions.

## Release checklist

In the backend virtual environment install `requirements.txt`. Gunicorn is for
Unix; local Windows development continues to use `runserver`. Load the protected
environment through the service manager or a secure operator session. With
`DJANGO_SETTINGS_MODULE=config.production`, run:

    python manage.py check --deploy
    python manage.py showmigrations --plan
    python manage.py migrate --plan
    python manage.py collectstatic --noinput

Review checks, pending migrations and the backup before separately approving
any `migrate` execution. Ensure `backend/media` exists and is writable by the
service if local uploads remain enabled. Static files and the frontend build
must be readable by Nginx. Configure the systemd service and validate with
`nginx -t` and `systemd-analyze verify` before enabling services. Start with
test provider credentials and verify HTTPS, SPA deep links, login, checkout
initialization and protected media in an isolated staging environment. Never
perform real transactions as a deployment smoke test.
Verify direct access and refresh at `/admin/dashboard`, the Django login at
`/django-admin/`, and authenticated `/api/adminpanel/` endpoints. Test maximum
valid multipart batches and rejected oversized files in isolated staging.

## Providers and webhooks

- Register the exact HTTPS frontend origin in Google OAuth and use the same
  client ID on both sides. Configure authorized redirect URIs if the chosen
  Google integration requires them.
- In the Razorpay **test** dashboard configure
  `https://<api-domain>/api/payments/razorpay-webhook/` with a unique webhook secret
  matching `RAZORPAY_WEBHOOK_SECRET`. The handler supports
  `payment.captured`, `payment.failed`, `refund.processed` and `refund.failed`.
  Keep the endpoint reachable over HTTPS and preserve the raw request body.
  Monitor delivery failures and reconciliation cases. Live mode is outside this
  preparation phase and is explicitly rejected by production settings.
- Shippo remains in test mode with a test token. Cloudinary credentials stay
  server-side. Enable public/private media flags only after validating access and
  backup plans. Use a private, authenticated delivery type for private assets.
- Configure SMTP with TLS and test delivery to a controlled mailbox. Keep
  credentials out of logs and source control.

## Scheduled maintenance

Use a reviewed systemd timer or cron job under the service account with the same
protected environment. Serialize each job with a lock and monitor exit codes.
Suggested starting points for operator review:

- `python manage.py clean_auth_rate_limits` periodically removes expired counters.
- `python manage.py expire_wallet_reservations` releases only verified failed or
  cancelled payment reservations. Monitor unresolved cases.
- `python manage.py process_referral_rewards --dry-run` is a review operation.
  Automatic crediting stays disabled until explicitly approved.
- `python manage.py sync_test_shipments --limit 100` synchronizes test tracking
  only. Schedule only if test tracking is desired.
- `python manage.py expire_coupon_reservations` contacts Razorpay test mode and
  can change expired orders. Review before scheduling; it is not a read-only job.
- `python manage.py reconcile_payment_evidence --payment-id <id>` verifies a
  selected payment read-only. `--apply` records evidence and requires review.

No timers are enabled by these templates.

## Backup and recovery

Use a restricted, encrypted backup destination outside the release directory.
Use PostgreSQL service configuration or a protected password file to avoid
putting credentials on the command line. Example commands with placeholders:

    umask 077
    pg_dump --format=custom --file=/secure-backups/zivara-YYYYMMDD.dump --dbname='service=zivara_backup'
    tar -C /srv/zivara-backend -czf /secure-backups/zivara-media-YYYYMMDD.tar.gz media

Back up the release artifact, migration journals/manifests and Cloudinary asset
identities as well. Restrict access to private media and journals. Use provider
backup/versioning controls for Cloudinary where available. Verify backup integrity
with `pg_restore --list` and periodically restore into a **separate** database
and isolated media directory. Define retention and off-host copies.

For rollback, stop writes and take a fresh backup. Restore the previous code
and frontend release only after checking schema compatibility. Restart and verify
health. If a database restore is necessary, obtain approval for the data-loss
window, restore into an isolated database first, reconcile payment and wallet
records, and plan the cutover. Never run a destructive restore against the
active database as a routine rollback. Preserve Cloudinary assets and originals.

Monitor service failures, Nginx errors, disk capacity, database health, backup
success and provider webhook delivery. Rotate credentials through the secret
manager if exposure is suspected. Review HSTS duration before enabling HTTPS;
subdomain coverage and preload are deliberately disabled.
