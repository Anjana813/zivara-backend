# Private image delivery

Set `CLOUDINARY_PRIVATE_MEDIA_ENABLED=true` only after configuring the backend
Cloudinary credentials and reviewing the deployment's media routing. The default
is false. This flag affects new profile and return evidence uploads only. Public
product/category storage is controlled separately. Existing local files remain
in place and are served through the authenticated endpoints.

Profile photos are delivered at `/api/accounts/profile-photos/<user_id>/` and
return evidence at `/api/orders/private-evidence/<image_id>/`. Owners and active,
unblocked administrators may access them. Responses are private and no-store.
Cloudinary authenticated assets are fetched server-side using signed URLs;
the browser receives image bytes only. Do not expose Cloudinary credentials.

## Deployment and rollback

Configure the web server/CDN to serve only public media directories directly
(`products/` and `categories/`). Deny direct access to all other media, including
legacy `profile_photos/` and `return_images/`. Django's URL rules cannot protect
files served directly by a proxy or object store. Remove any existing public
cache entries for private media as part of deployment. Verify these rules before
enabling private uploads. Do not expose the media root as a public static alias.

Apply the two field-storage migrations during deployment. They change Django's
field state without rewriting stored names or moving files. To roll back new
uploads, disable the private flag and retain the Cloudinary configuration and
authenticated delivery code for previously uploaded assets. No existing images
are migrated automatically.

Old private Cloudinary assets are deleted after commit only when no profile or
return image references them. Legacy local files are retained. Cleanup failures
are logged without credentials; reconcile assets tagged `zivara_private_managed`
against database references before deleting any orphan. An upload followed by
a database rollback can leave an orphan, and cleanup is not a durable queue.
Review retention requirements before removing evidence. Provider access and
delivery must be verified in the deployment environment.
