# Payment evidence

Customer refund, review and referral checks use local evidence only. A settled
online payment requires a captured attempt matching its payment ID, amount,
gateway order ID and INR currency, with a verification timestamp and source.
Checkout records this evidence only after validating the gateway response.
COD requires the recorded collection reference, timestamp and collecting
administrator. Wallet tender requires matching order-linked debits owned by
the order customer. Refund states do not erase the original tender.

Migration 0008 adds empty evidence fields. It does not infer evidence from old
payment statuses or alter financial amounts. Existing attempts without these
fields are excluded until independently reconciled. This can temporarily
restrict refunds, reviews and referral eligibility for historical orders.

After approving and applying the migration, an operator can verify one
settled payment using the read-only gateway fetch below. The default command
does not write. Use the internal payment primary key, not the order number.

    python manage.py reconcile_payment_evidence --payment-id <id>

After reviewing the result, an authorized operator may explicitly persist the
verified evidence:

    python manage.py reconcile_payment_evidence --payment-id <id> --apply

The command never changes payment amounts, statuses, orders or wallet balances.
Gateway errors, mismatches and duplicate captures require manual investigation.
It uses the configured gateway environment; verify the environment before use.

Dashboard reports retain their bounded, read-only legacy gateway lookup for
pre-ledger payments. This does not persist evidence or authorize customer
operations. Reporting periods and refund eligibility remain separate.
