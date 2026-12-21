# Referral reward processing

The processor credits the referrer after a verified customer has a delivered,
fully paid purchase whose retained merchandise value meets the association's
saved threshold. It uses the actual order's delivered tracking entry. Test
shipment events do not establish delivery.

The default policy is a ₹100 reward for the referrer and a ₹1,500 minimum
qualifying purchase. Administrators can change these values in Referral
Settings. New associations snapshot the current settings, including during OTP
verification. Existing pending associations and credited rewards retain their
original amounts.

Qualification uses retained merchandise after product and coupon discounts,
excluding shipping and taxes. Existing associations retain their saved threshold.

## Return period

The standard return period ends seven days after the first confirmed delivered
order tracking timestamp. `RETURN_WINDOW_DAYS` and `REFERRAL_RETURN_WINDOW_DAYS`
share the same policy. Orders without confirmed delivery timestamps require
review. Staff can authorize a documented legal or approved exception in the
Django admin. Existing return requests remain accessible and can be processed.

Automatic crediting is disabled by default. Keep
`REFERRAL_AUTO_CREDIT_ENABLED` unset or false until the return policy and
verification workflow have been validated. Unresolved returns and refunds
prevent qualification.

## Local operation

After applying the referral migration and configuring the return period, run
from `backend`.

```powershell
python manage.py process_referral_rewards --dry-run
python manage.py process_referral_rewards
```

The first command reports decisions without writing rewards or wallet entries.
The second processes pending rewards and reviews previously credited purchases.
Repeated runs use the same wallet operation reference. A late return or other
change that invalidates a credited purchase creates a `ReferralReconciliation`
record for manual review. No wallet debit is made automatically.

## Scheduling

Run the second command periodically using the deployment's scheduler, with the
same database and settings as the application. For example, an hourly cron job
can run the following after substituting the deployment paths.

```cron
0 * * * * cd /path/to/ZIVARA/backend && /path/to/venv/bin/python manage.py process_referral_rewards
```

On Windows, use Task Scheduler with the backend directory as the working
directory and the virtual environment's Python executable as the program.
Monitor nonzero exit codes and review reconciliation records. Concurrent runs
are protected by database row locks and the wallet operation reference.
