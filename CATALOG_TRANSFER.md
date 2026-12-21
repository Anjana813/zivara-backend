# Catalog-only transfer

The command exports categories, products, variants and product images with their
original IDs and stored image references. It excludes users, orders, payments,
reviews, wallets, reservations and historical stock movements. No Cloudinary
requests are made. The destination must use the same Cloudinary cloud and have
access to the existing assets. Local file references would require a separately
reviewed media transfer.

## Stock policy

For each variant, opening stock is physical stock minus outstanding reservation
deltas. Inactive variants remain inactive. Negative reservations or reservations
above physical stock stop the export. No reservations are copied. Each imported
variant gets one opening movement from zero to its exported stock.

Freeze catalog and stock changes during the final cutover. Existing orders and
reservations remain in the source system. Resolve their fulfillment and any
subsequent releases before switching traffic to avoid selling stock twice.
Re-export and review the totals immediately before cutover.

## Export

Run from the backend directory with the source PostgreSQL environment loaded.
Choose a restricted directory outside every Git repository. The file must not
already exist. On Windows restrict its ACL to the operator; on Linux use a
directory with mode 0700 and umask 077.

    python manage.py catalog_transfer export /secure/catalog/catalog.json

The JSON includes a SHA-256 integrity checksum and source database fingerprint.
The checksum detects corruption, not malicious modification. Transfer it over a
secure channel and keep it outside Git. Do not edit it.

## Validate and import

The automated verification uses Django's separate PostgreSQL test database.
Set CATALOG_TEST_EXPORT to the absolute export path and run

    python manage.py test products.test_catalog_transfer --noinput

For the final destination, provision a separate empty PostgreSQL database,
prepare its schema through the normal reviewed migrations, and securely load
its DB_NAME, DB_USER, DB_PASSWORD, DB_HOST and DB_PORT into the process.
Confirm the target connection before import. Never point this at the source.
The import refuses a matching source fingerprint or a nonempty catalog/ledger.
Replace the example target name and file path with the intended values.

    python manage.py catalog_transfer import /secure/catalog/catalog.json --confirm-target zivara_catalog_new
    python manage.py catalog_transfer verify /secure/catalog/catalog.json

The import is atomic and checks relationships and opening movements before
commit. Verification compares all catalog fields and opening movements against
the snapshot; run it before allowing writes. The destination must be empty and
the database role must be able to lock catalog tables and reset their sequences.
No existing development records are changed by export.
