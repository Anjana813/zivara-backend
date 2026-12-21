# Financial integrity deployment notes

## Migration review

* payments 0008 adds blank verification metadata; it does not infer captures.
* payments 0009 protects collection/refund actors and requires positive payment
  and gateway attempt amounts.
* products 0010 protects stock audit references and checks the movement delta.
* wallet 0004 protects wallet, customer and order links and checks nonnegative
  balance snapshots when present.

These migrations are not applied automatically. Before approval, back up the
database and run read-only checks against the target database:

    python manage.py shell -c "from payments.models import Payment, GatewayPaymentAttempt; print('invalid payments:', Payment.objects.filter(amount__lte=0).count(), 'invalid attempts:', GatewayPaymentAttempt.objects.filter(amount__lte=0).count())"
    python manage.py shell -c "from products.models import StockMovement; from django.db.models import F; print('invalid stock deltas:', StockMovement.objects.exclude(changed_quantity=F('updated_quantity')-F('previous_quantity')).count())"
    python manage.py shell -c "from wallet.models import WalletTransaction; from django.db.models import F; print('negative snapshots:', WalletTransaction.objects.filter(balance_after__lt=0).count(), 'foreign order entries:', WalletTransaction.objects.filter(order__isnull=False).exclude(wallet__user_id=F('order__user_id')).count())"

Do not rewrite financial history to pass a constraint. Investigate exceptions
before applying the migrations. Adding constraints can lock large tables;
schedule deployment and assess table sizes first.

## Historical payment evidence

Migration 0008 does not validate old captures. Existing online payments
without matching evidence remain unavailable to customer financial workflows
until independently reconciled. See payments/PAYMENT_EVIDENCE.md. After
migration approval, use the read-only command for each candidate:

    python manage.py reconcile_payment_evidence --payment-id <internal-id>

Only an authorized operator should use `--apply` after reviewing the gateway
environment and evidence. The command records verification metadata without
changing amounts, payment status, balances or orders. Mismatches and duplicate
captures require manual investigation.

## Operational boundaries

Wallet operations lock the wallet and require matching order ownership and
purpose. Stock operations lock variants and validate references and reservation
quantities. Existing refund and referral services retain their own transaction
locks and stable operation references. ORM deletion of protected financial
records is rejected, including bulk deletes. Database administrators can still
perform raw SQL or truncate tables, so restrict database privileges and retain
backups. Existing inconsistent records are not repaired automatically.
