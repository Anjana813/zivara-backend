# Google account linking and recovery

Google ID tokens are verified server-side. Sign-in identifies an account by the
verified Google subject, never by email alone. New Google accounts have an
unusable password. No existing subjects are inferred during migration.

Existing password accounts must sign in with their password, then POST
`id_token` and `password` to `/api/accounts/google/link/` with their authenticated
session. The verified Google email must match the account. The same endpoint
can link an administrator after authenticated password sign-in; admin Google
login remains restricted to linked administrators.

An unused inactive registration can explicitly recover through
`/api/accounts/google/recover/` with `id_token` and `confirm_recovery: true`.
This requires a Google-authoritative email (Gmail or a matching hosted domain),
an unverified registration challenge, and no account history. Recovery removes
the old password, revokes sessions and challenges, and invalidates staged
referrals. Password authentication can be enabled only through the existing
verified password reset flow. Other cases require account recovery through
support. Customer My Profile provides explicit linking, and the login page
provides a separate confirmed recovery flow. Profile exposes only boolean
linking and password availability indicators.

Apply the new migration before serving this code. It stops if case-insensitive
email duplicates exist. Resolve those manually with verified ownership before
retrying. Existing Google-only accounts without a recorded subject must
reauthenticate through a verified password reset and link, or use support if
that flow is unavailable.

Previously auto-activated accounts cannot be reliably identified from the
current schema. Review historical authentication logs where available and
require affected customers to reset credentials and revoke sessions. Do not
backfill Google subjects from email addresses.
