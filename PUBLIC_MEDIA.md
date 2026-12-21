# Public image storage

Product and category images use a field-specific adapter. Profile photos and
return evidence retain their existing storage and authorization behavior.
The default is local storage. Set `CLOUDINARY_PUBLIC_MEDIA_ENABLED=true` on
the backend after applying the migrations and configuring the existing
Cloudinary environment variables. No provider call occurs during startup.

Managed references have the form
`cloudinary-public/zivara/products/<uuid>` or
`cloudinary-public/zivara/categories/<uuid>`. Local references remain
unchanged. The adapter generates HTTPS delivery URLs for managed references
even if new cloud uploads are later disabled. Keep the Cloudinary configuration
available while any managed references remain.

## Migrations

`categories/0004` and `products/0009` change the Django field storage state.
`products/0009` also creates the public-image cleanup queue. No existing
image values are rewritten. Review and apply these migrations in the intended
environment before enabling uploads. No migration is applied automatically.

## Cleanup and rollback

Replacement and hard deletion queue only managed cloud assets after commit.
The worker checks both product and category references, including soft-deleted
records, before deletion. Local files are deliberately retained. Failures stay
in the queue. Soft deletion retains the asset.

Cloud uploads cannot be rolled back by a database transaction. Every upload
has the `zivara_public_managed` tag. An upload followed by a database rollback
can leave an orphan. The following commands are opt-in operational actions.

```bash
python manage.py reconcile_public_images
python manage.py reconcile_public_images --scan-orphans
python manage.py reconcile_public_images --scan-orphans --queue-orphans
python manage.py reconcile_public_images --retry-cleanup
```

The scan reads Cloudinary inventory, considers only tagged managed IDs older
than 24 hours, and excludes referenced assets. Queueing does not delete.
Retrying cleanup deletes unreferenced queued cloud assets. Review the queue and
backups before running it. If the database is unavailable when queueing, the
tagged inventory scan can recover unreferenced assets.

For rollback, disable new cloud uploads and retain the adapter, configuration,
and existing managed references. Restore references from a verified backup if
needed. Do not delete cloud assets or local originals as part of rollback.
