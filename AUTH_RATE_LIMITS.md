# Authentication rate limits

Counters use PostgreSQL's unique key and atomic INSERT ... ON CONFLICT update.
They are shared by all application workers using the same database. No cache
server is required. The counter key is an HMAC using Django's SECRET_KEY; keep
that key consistent across workers. Rotating it starts fresh counter windows.
Counter storage failures fail closed with HTTP 503.

Apply accounts migration 0014 before serving this code. Schedule
`python manage.py clean_auth_rate_limits` periodically (for example hourly)
to remove expired counters. The command does not remove active windows.
Monitor table size, database availability and 429/503 rates.

Limits use fixed windows beginning at the first request. Password login
reserves an attempt before verification and releases it on success. In-flight
attempts temporarily occupy capacity; failures remain until the window ends.
Customer and admin account counters are separate. IP counters cover all
requests, including successes. OTP challenge exhaustion remains separately
enforced by Phase A2.

Defaults and environment overrides are in config/settings.py. Login and admin
login allow five failures per 900 seconds, registration five requests per IP
per 900 seconds, resend and forgot three per identity per 900 seconds, and
Google ten per IP per 60 seconds. Linking also allows five attempts per
authenticated account per 900 seconds. Login IP and shared sensitive IP
budgets provide additional protection. Successful password logins still count
toward the IP budget. Set positive limits and windows.

By default only REMOTE_ADDR is used. Set AUTH_TRUSTED_PROXY_CIDRS to a
comma-separated list of the actual trusted reverse-proxy network ranges
only when the application is reachable exclusively through those proxies.
Configure the edge to replace or safely append X-Forwarded-For. The application
walks the chain right to left, stopping at the first untrusted address.
Never trust an entire client network or accept direct traffic from untrusted
clients through a trusted proxy address. Without this configuration, users
behind a proxy share its IP budget.

The application follows the OWASP account-based throttling and temporary
lockout guidance. DRF's built-in throttles have documented race conditions,
so strict counters are implemented in PostgreSQL.

- https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html
- https://cheatsheetseries.owasp.org/cheatsheets/Forgot_Password_Cheat_Sheet.html
- https://www.django-rest-framework.org/api-guide/throttling/
