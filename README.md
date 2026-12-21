# ZIVARA backend

Django REST API for the ZIVARA storefront and admin.

## Local development

Create a Python virtual environment, install requirements.txt and copy
.env.example to a local .env. Supply your own PostgreSQL and test provider
configuration securely. Never commit .env.

    python -m venv venv
    # Activate venv for your operating system
    pip install -r requirements.txt
    python manage.py check
    python manage.py runserver

Use an isolated PostgreSQL test database for tests:

    python manage.py test
    python manage.py makemigrations --check --dry-run

## Deployment preparation

See deploy/PRODUCTION.md for the backend-only Nginx, Gunicorn, systemd,
PostgreSQL, HTTPS, CORS, OAuth, test webhook and backup setup. Templates
contain placeholders and do not provision infrastructure. The frontend is
deployed separately. Keep private media behind authenticated API endpoints.
