# Media migration and recovery

No migration runs automatically. The default command and --dry-run only read
database references and local files. They do not create a journal or contact
Cloudinary. --verify additionally reads Cloudinary asset metadata.

## Prepare

1. Back up PostgreSQL using a securely configured PostgreSQL service entry.
   For example, run `pg_dump --format=custom --file=ZIVARA-before-media.dump "service=zivara_backup"`.
   Store the dump outside the repository with restricted access and test restore
   into a separate database. Do not put passwords in commands or source files.
2. Back up the entire local media directory, for example from the project root
   in PowerShell, `Compress-Archive -LiteralPath backend/media -DestinationPath <secure-backup-path>/media.zip`.
   Verify the archive and preserve the original files.
3. Back up source from a reviewed clean Git revision with
   `git archive --format=zip --output=<secure-backup-path>/source.zip HEAD`.
   Check tracked files for secrets first. This excludes uncommitted changes.
   Never archive .env files, credentials, virtual environments or media.
4. From backend, run `python manage.py migrate_media_to_cloudinary --dry-run --scope all`.
   Review counts, missing files and orphans. Then explicitly create a private
   reference snapshot with `python manage.py snapshot_media_references --scope all`.
   This writes a JSONL snapshot under backend/.media-migration, without changing
   database records. Protect and back up this directory separately.

## Commands

From backend, with PostgreSQL available:

```powershell
python manage.py migrate_media_to_cloudinary --dry-run --scope products --batch-size 200
python manage.py migrate_media_to_cloudinary --dry-run --scope categories
python manage.py migrate_media_to_cloudinary --dry-run --scope profiles
python manage.py migrate_media_to_cloudinary --dry-run --scope return-evidence
python manage.py migrate_media_to_cloudinary --verify --scope all
```

Scopes are products, categories, profiles, return-evidence and all. Batch size
controls database cursor chunks (1–1000), not the total number migrated.
Verification checks provider identity and delivery type for existing managed
references. It does not establish the original content checksum for older assets.

Only after reviewing backups, dry-run results, flags and provider configuration,
an operator may explicitly run the following. These commands upload and update
references. They are examples, not automatic deployment steps.

```powershell
python manage.py migrate_media_to_cloudinary --scope categories --apply
python manage.py migrate_media_to_cloudinary --scope categories --apply --resume
python manage.py migrate_media_to_cloudinary --scope categories --verify
```

Enable the matching public/private Cloudinary feature flags before applying.
The journal stores one atomic JSON file per scoped record under
backend/.media-migration. It records the original reference, new managed
reference, public ID, checksum, status and attempts before uploading. A PostgreSQL
session advisory lock serializes migration and rollback commands. Reference
updates lock the row and compare the original value; normal replacement cleanup
is bypassed. Private IDs are scoped to the record and uploaded as authenticated.
The command verifies provider identity and checksum metadata before updating.
An interrupted upload is recovered using the same ID with --resume. Failed
or uncertain uploads retain the original reference and journal. Existing
references changed by another process are never overwritten.

Keep the journal on a restricted, durable filesystem shared by all operators.
Use OS ACLs on Windows. Never serve it through a web server or commit it.
Preserve it with the database and media backups. Do not run migrations from
multiple independent journal locations. Journal files can contain private
identifiers even though they contain no credentials or signed URLs.

## Rollback

```powershell
python manage.py rollback_media_migration --scope categories
python manage.py rollback_media_migration --scope categories --apply --confirm ROLLBACK
```

The first command previews. The second restores only references still equal
to the migrated value, after validating the original local file and checksum.
Newer replacements are left alone. No Cloudinary assets or local files are
deleted. Rollback cannot recover missing originals without a media backup.
Keep Cloudinary credentials and delivery adapters available for references that
remain cloud-backed. Investigate failed journal entries and verify again before
any future cleanup. This workflow never deletes assets.

## Limitations

The checksum in Cloudinary context is supplied at upload and checked against
provider metadata; it is not an independent download-and-hash verification.
Database and filesystem/cloud operations cannot form one distributed
transaction. Keep the journal to recover after a crash. Journal durability
depends on the filesystem and backups. Orphan detection covers the four known
local directories and excludes symlinks; it does not classify unrelated media.
No existing private files are migrated merely by running a dry-run.
