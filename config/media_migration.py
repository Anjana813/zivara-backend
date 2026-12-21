"""Explicit, resumable migration of referenced local media. Never deletes assets."""
import hashlib
import json
import os
import re
import tempfile
import warnings
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

import cloudinary.api
import cloudinary.uploader
from cloudinary.exceptions import NotFound
from django.conf import settings
from django.db import connection, transaction
from PIL import Image

from config.private_media import private_identity, PREFIX as PRIVATE_PREFIX
from config.public_media import cloud_public_id, PREFIX as PUBLIC_PREFIX


class MigrationProblem(Exception):
    """Safe, non-sensitive error code."""


def unmanaged_cloud_reference(ref):
    try:
        url = urlsplit(ref or "")
        return url.scheme in ("http", "https") and url.hostname == "res.cloudinary.com"
    except ValueError:
        return False


def scopes():
    from products.models import ProductImage
    from categories.models import Category
    from accounts.models import User
    from orders.models import ReturnImage
    return {
        "products": (ProductImage, "image", "products/", "products", "upload"),
        "categories": (Category, "image", "categories/", "categories", "upload"),
        "profiles": (User, "profile_photo", "profile_photos/", "profile_photos", "authenticated"),
        "return-evidence": (ReturnImage, "image", "return_images/", "return_evidence", "authenticated"),
    }


def managed(scope, ref):
    if not ref:
        return False
    _, _, _, namespace, delivery = scopes()[scope]
    if delivery == "authenticated":
        return bool(private_identity(ref, namespace))
    public_id = cloud_public_id(ref)
    return bool(public_id and public_id.startswith(f"zivara/{namespace}/"))


def local_path(scope, name):
    prefix = scopes()[scope][2]
    if (not isinstance(name, str) or not name.startswith(prefix) or "\\" in name
            or any(p in ("", ".", "..") for p in name.split("/")) or ":" in name):
        raise MigrationProblem("unsafe_or_unsupported_reference")
    root = Path(settings.MEDIA_ROOT).resolve()
    raw = root / name
    # Reject symlinks, including links inside an otherwise valid namespace.
    if any(p.is_symlink() for p in [raw, *raw.parents] if p != root and p.is_relative_to(root)):
        raise MigrationProblem("unsafe_path")
    path = raw.resolve()
    if not path.is_relative_to(root / prefix.rstrip("/")):
        raise MigrationProblem("unsafe_path")
    return path


def checksum_and_validate(scope, name):
    path = local_path(scope, name)
    if not path.is_file():
        raise MigrationProblem("missing_file")
    if path.stat().st_size > 5 * 1024 * 1024:
        raise MigrationProblem("file_too_large")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                fmt = image.format
                image.verify()
        allowed = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp"}
        if fmt not in allowed:
            raise MigrationProblem("unsupported_image")
        digest = hashlib.sha256()
        with path.open("rb") as source:
            for chunk in iter(lambda: source.read(65536), b""):
                digest.update(chunk)
        return path, digest.hexdigest(), allowed[fmt]
    except MigrationProblem:
        raise
    except Exception:
        raise MigrationProblem("invalid_image") from None


def identity(scope, pk, original, checksum, fmt):
    namespace, delivery = scopes()[scope][3:]
    key = hashlib.sha256(f"{scope}:{pk}:{original}:{checksum}".encode()).hexdigest()
    # The record identity is included even for identical private files.
    public_id = f"zivara/{namespace}/{key[:32]}"
    reference = (f"{PRIVATE_PREFIX}{public_id}.{fmt}" if delivery == "authenticated"
                 else f"{PUBLIC_PREFIX}{public_id}")
    return key, public_id, reference


class Journal:
    def __init__(self, directory):
        self.root = Path(directory)

    def entries(self):
        if self.root.is_symlink():
            raise MigrationProblem("unsafe_journal")
        if not self.root.exists():
            return
        for path in sorted(self.root.glob("*.json")):
            if path.is_symlink() or not re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
                raise MigrationProblem("invalid_journal")
            with path.open(encoding="utf-8") as source:
                  entry = json.load(source)

        yield entry

    def get(self, key):
        if self.root.is_symlink():
            raise MigrationProblem("unsafe_journal")
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise MigrationProblem("invalid_journal")
        path = self.root / (key + ".json")
        if not path.exists():
            return None
        if path.is_symlink():
            raise MigrationProblem("invalid_journal")
        with path.open(encoding="utf-8") as source:
            return json.load(source)

    def write(self, entry):
        key = entry["migration_id"]
        if not re.fullmatch(r"[0-9a-f]{64}", key):
            raise MigrationProblem("invalid_journal")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink():
            raise MigrationProblem("unsafe_journal")
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".pending-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as output:
                json.dump(entry, output, indent=2, sort_keys=True)
                output.flush()
                os.fsync(output.fileno())
            os.replace(tmp, self.root / (key + ".json"))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)


@contextmanager
def migration_lock():
    # Session advisory lock serializes apply and rollback across PostgreSQL hosts.
    if connection.vendor != "postgresql":
        raise MigrationProblem("postgresql_required")
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s)", [734218601])
        acquired = cursor.fetchone()[0]
    if not acquired:
        raise MigrationProblem("migration_already_running")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [734218601])


def verify_asset(public_id, delivery, checksum):
    try:
        result = cloudinary.api.resource(public_id, resource_type="image", type=delivery,
                                        context=True, timeout=20)
    except NotFound:
        return False
    except Exception:
        raise MigrationProblem("provider_verification_failed") from None
    if not isinstance(result, dict):
        raise MigrationProblem("provider_identity_mismatch")
    context = (result.get("context") or {}).get("custom") or {}
    if (result.get("public_id") != public_id or result.get("resource_type") != "image"
            or result.get("type") != delivery or (checksum and context.get("zivara_sha256") != checksum)):
        raise MigrationProblem("provider_identity_mismatch")
    return True


def upload_asset(path, public_id, delivery, checksum):
    try:
        from io import BytesIO
        with path.open("rb") as local:
            data = local.read(5 * 1024 * 1024 + 1)
        if len(data) > 5 * 1024 * 1024 or hashlib.sha256(data).hexdigest() != checksum:
            raise MigrationProblem("source_changed")
        with BytesIO(data) as source:
            result = cloudinary.uploader.upload(
                source, public_id=public_id, resource_type="image", type=delivery,
                overwrite=False, unique_filename=False, timeout=20,
                context={"zivara_sha256": checksum},
                tags=["zivara_private_managed" if delivery == "authenticated" else "zivara_public_managed"],
            )
    except MigrationProblem:
        raise
    except Exception:
        raise MigrationProblem("upload_failed_or_uncertain") from None
    if (not isinstance(result, dict) or result.get("public_id") != public_id
            or result.get("resource_type") != "image" or result.get("type") != delivery
            or result.get("existing")):
        raise MigrationProblem("upload_response_mismatch")


def migrate_one(scope, pk, original, journal, resume=False):
    model, field, _, _, delivery = scopes()[scope]
    current = model.objects.filter(pk=pk).values_list(field, flat=True).first()
    if current != original:
        return "skipped"
    path, checksum, fmt = checksum_and_validate(scope, original)
    key, public_id, new = identity(scope, pk, original, checksum, fmt)
    previous = journal.get(key)
    if previous and not resume:
        return "skipped"
    entry = previous or {
        "migration_id": key, "scope": scope, "model": model._meta.label,
        "record_id": pk, "field": field, "original": original, "new": new,
        "public_id": public_id, "resource_type": "image", "delivery_type": delivery,
        "checksum": checksum, "attempt_count": 0,
    }
    from django.utils import timezone
    entry.update(status="prepared", error="", timestamp=timezone.now().isoformat(),
                 attempt_count=entry["attempt_count"] + 1)
    journal.write(entry)  # Persist the deterministic identity before any external side effect.
    try:
        if not verify_asset(public_id, delivery, checksum):
            storage = model._meta.get_field(field).storage
            storage.upload_migration(path, public_id, checksum)
            if not verify_asset(public_id, delivery, checksum):
                raise MigrationProblem("uploaded_asset_not_found")
        entry["status"] = "uploaded"
        journal.write(entry)
        with transaction.atomic():
            current = model.objects.select_for_update().filter(pk=pk).values_list(field, flat=True).first()
            if current == new:
                pass  # A prior commit succeeded before the journal was updated.
            elif current != original:
                raise MigrationProblem("reference_changed")
            else:
                # QuerySet.update deliberately avoids replacement cleanup signals.
                model.objects.filter(pk=pk, **{field: original}).update(**{field: new})
        entry["status"] = "migrated"
        journal.write(entry)
        return "migrated"
    except Exception as exc:
        entry["status"] = "failed"
        entry["error"] = str(exc) if isinstance(exc, MigrationProblem) else "database_or_journal_error"
        journal.write(entry)
        return "failed"


def rollback_entry(entry, journal, apply=False):
    scope = entry["scope"]
    model, field, _, _, _ = scopes()[scope]
    if entry["model"] != model._meta.label or entry["field"] != field:
        raise MigrationProblem("invalid_journal")
    path, checksum, fmt = checksum_and_validate(scope, entry["original"])
    if checksum != entry["checksum"]:
        raise MigrationProblem("original_checksum_changed")
    key, public_id, reference = identity(scope, entry["record_id"], entry["original"], checksum, fmt)
    if (entry["migration_id"] != key or entry["public_id"] != public_id or entry["new"] != reference
            or not managed(scope, entry["new"])):
        raise MigrationProblem("invalid_journal")
    if not apply:
        current = model.objects.filter(pk=entry["record_id"]).values_list(field, flat=True).first()
        return "restorable" if current == entry["new"] else "skipped"
    with transaction.atomic():
        current = model.objects.select_for_update().filter(pk=entry["record_id"]).values_list(field, flat=True).first()
        if current != entry["new"]:
            return "skipped"
        model.objects.filter(pk=entry["record_id"], **{field: entry["new"]}).update(**{field: entry["original"]})
    entry["status"] = "rolled_back"
    journal.write(entry)
    return "rolled_back"
