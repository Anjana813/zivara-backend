"""Field-specific public image storage. Private files never use this adapter."""
import logging
import re
from urllib.parse import urlsplit
from uuid import uuid4

import cloudinary.uploader
from cloudinary.utils import cloudinary_url
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage
from django.db import transaction
from django.utils.deconstruct import deconstructible
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)
PREFIX = "cloudinary-public/"
TAG = "zivara_public_managed"
PUBLIC_ID = re.compile(r"zivara/(products|categories)/[0-9a-f]{32}\Z")


class PublicImageUploadError(APIException):
    status_code = 503
    default_detail = "Image storage is unavailable. Please try again."
    default_code = "image_storage_unavailable"


def cloud_public_id(name):
    if isinstance(name, str) and name.startswith(PREFIX):
        public_id = name[len(PREFIX):]
        if PUBLIC_ID.fullmatch(public_id):
            return public_id
    return None


def delivery_url(public_id):
    url, _ = cloudinary_url(public_id, resource_type="image", type="upload", secure=True)
    if urlsplit(url).scheme != "https":
        raise ValueError("A secure image URL is required.")
    return url


def public_reference_url(name):
    """Resolve names returned by database annotations without fetching assets."""
    public_id = cloud_public_id(name)
    return delivery_url(public_id) if public_id else name or None


def has_public_references(name):
    """Conservatively retain assets also referenced by a stored delivery URL."""
    from categories.models import Category
    from products.models import ProductImage
    from django.db.models import Q

    public_id = cloud_public_id(name)
    if not public_id:
        return True
    matching = Q(image=name) | Q(image__contains=public_id)
    return ProductImage.objects.filter(matching).exists() or Category.objects.filter(matching).exists()


def image_url(field, request=None):
    """Resolve local and managed image references without prefixing absolute URLs."""
    if not field or not field.name:
        return None
    if urlsplit(field.name).scheme in ("http", "https"):
        url = field.name
    else:
        url = field.url
    return request.build_absolute_uri(url) if request and not urlsplit(url).netloc else url


@deconstructible
class PublicImageStorage(Storage):
    def __init__(self, namespace):
        if namespace not in ("products", "categories"):
            raise ValueError("Unsupported public image namespace.")
        self.namespace = namespace
        self.local = FileSystemStorage()

    def upload_migration(self, path, public_id, checksum):
        from config.media_migration import MigrationProblem, upload_asset
        if not PUBLIC_ID.fullmatch(public_id) or not public_id.startswith(f"zivara/{self.namespace}/"):
            raise MigrationProblem("invalid_asset_identity")
        upload_asset(path, public_id, "upload", checksum)

    def _save(self, name, content):
        if not settings.CLOUDINARY_PUBLIC_MEDIA_ENABLED:
            return self.local.save(name, content)
        if not all((settings.CLOUDINARY_CLOUD_NAME, settings.CLOUDINARY_API_KEY, settings.CLOUDINARY_API_SECRET)):
            raise PublicImageUploadError()
        public_id = f"zivara/{self.namespace}/{uuid4().hex}"
        if hasattr(content, "seek"):
            content.seek(0)
        try:
            result = cloudinary.uploader.upload(
                content, public_id=public_id, resource_type="image", type="upload",
                overwrite=False, unique_filename=False, tags=[TAG], timeout=20,
            )
        except Exception:
            raise PublicImageUploadError() from None
        if (not isinstance(result, dict) or result.get("public_id") != public_id or result.get("existing")
                or not str(result.get("secure_url", "")).startswith("https://")
                or result.get("type", "upload") != "upload"
                or result.get("resource_type", "image") != "image"):
            raise PublicImageUploadError()
        return PREFIX + public_id

    def url(self, name):
        public_id = cloud_public_id(name)
        if public_id:
            return delivery_url(public_id)
        if urlsplit(name).scheme in ("http", "https"):
            return name
        return self.local.url(name)

    def exists(self, name):
        # Managed names are immutable UUIDs; existence is not a remote probe.
        return bool(cloud_public_id(name)) or self.local.exists(name)

    def path(self, name):
        if cloud_public_id(name):
            raise NotImplementedError("Cloud images do not have local paths.")
        return self.local.path(name)

    def _open(self, name, mode="rb"):
        if not cloud_public_id(name):
            return self.local.open(name, mode)
        if mode not in ("r", "rb"):
            raise ValueError("Cloud images are read-only.")
        import requests
        response = requests.get(self.url(name), timeout=15)
        response.raise_for_status()
        return ContentFile(response.content, name=name)

    def size(self, name):
        if not cloud_public_id(name):
            return self.local.size(name)
        with self._open(name) as image:
            return image.size

    def delete(self, name):
        # Local originals are retained throughout this rollout.
        if cloud_public_id(name):
            transaction.on_commit(lambda: queue_cleanup(name), robust=True)


def queue_cleanup(name):
    if not cloud_public_id(name):
        return
    try:
        from products.models import PublicImageCleanup
        job, _ = PublicImageCleanup.objects.get_or_create(name=name)
        cleanup_public_image(job.pk)
    except Exception as exc:
        # No provider messages or credentials in logs.
        logger.error("Public image cleanup could not be queued (%s).", type(exc).__name__)


def cleanup_public_image(job_id):
    from products.models import PublicImageCleanup

    with transaction.atomic():
        job = PublicImageCleanup.objects.select_for_update().get(pk=job_id)
        if job.status == "deleted":
            return "deleted"
        public_id = cloud_public_id(job.name)
        if not public_id or not settings.CLOUDINARY_PUBLIC_MEDIA_ENABLED:
            return "pending"
        if has_public_references(job.name):
            job.status = "referenced"
            job.save(update_fields=["status", "updated_at"])
            return "referenced"
        try:
            result = cloudinary.uploader.destroy(public_id, resource_type="image", type="upload", invalidate=True, timeout=20)
            if result.get("result") not in ("ok", "not found"):
                raise ValueError("Unexpected cleanup response.")
        except Exception as exc:
            job.status = "pending"
            job.last_error = type(exc).__name__
            job.save(update_fields=["status", "last_error", "updated_at"])
            return "pending"
        job.status = "deleted"
        job.last_error = ""
        job.save(update_fields=["status", "last_error", "updated_at"])
        return "deleted"
