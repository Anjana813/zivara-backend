"""Private profile and return images. Cloud delivery URLs never leave the server."""
import logging
import re
from io import BytesIO
from pathlib import PurePosixPath
from urllib.parse import urlsplit
from uuid import uuid4

import cloudinary.uploader
from cloudinary.utils import cloudinary_url
from django.conf import settings
from django.core.files.storage import FileSystemStorage, Storage
from django.db import transaction
from django.http import FileResponse, Http404
from django.utils.deconstruct import deconstructible
from rest_framework.exceptions import APIException

logger = logging.getLogger(__name__)
PREFIX = "cloudinary-private/"
IDENTITY = re.compile(r"zivara/(profile_photos|return_evidence)/([0-9a-f]{32})\.(jpg|jpeg|png|webp)\Z")
FORMATS = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}
LOCAL_PREFIX = {"profile_photos": "profile_photos/", "return_evidence": "return_images/"}
MAX_BYTES = 5 * 1024 * 1024


class PrivateImageUnavailable(APIException):
    status_code = 503
    default_detail = "Private image storage is unavailable. Please try again."


def private_identity(name, namespace=None):
    if not isinstance(name, str) or not name.startswith(PREFIX):
        return None
    match = IDENTITY.fullmatch(name[len(PREFIX):])
    if not match or (namespace and match.group(1) != namespace):
        return None
    return (f"zivara/{match.group(1)}/{match.group(2)}", match.group(3))


def valid_local_name(name, namespace):
    return (isinstance(name, str) and name.startswith(LOCAL_PREFIX[namespace])
            and "\\" not in name and not any(part in ("", ".", "..") for part in name.split("/"))
            and not PurePosixPath(name).is_absolute())


@deconstructible
class PrivateImageStorage(Storage):
    def __init__(self, namespace):
        if namespace not in LOCAL_PREFIX:
            raise ValueError("Unsupported private image namespace.")
        self.namespace = namespace
        self.local = FileSystemStorage()

    def upload_migration(self, path, public_id, checksum):
        from config.media_migration import MigrationProblem, upload_asset
        if not re.fullmatch(rf"zivara/{self.namespace}/[0-9a-f]{{32}}", public_id):
            raise MigrationProblem("invalid_asset_identity")
        upload_asset(path, public_id, "authenticated", checksum)

    def _save(self, name, content):
        if not settings.CLOUDINARY_PRIVATE_MEDIA_ENABLED:
            return self.local.save(name, content)
        if not all((settings.CLOUDINARY_CLOUD_NAME, settings.CLOUDINARY_API_KEY, settings.CLOUDINARY_API_SECRET)):
            raise PrivateImageUnavailable()
        public_id = f"zivara/{self.namespace}/{uuid4().hex}"
        if hasattr(content, "seek"):
            content.seek(0)
        try:
            result = cloudinary.uploader.upload(content, public_id=public_id, resource_type="image",
                type="authenticated", overwrite=False, unique_filename=False, timeout=20,
                tags=["zivara_private_managed"])
        except Exception:
            raise PrivateImageUnavailable() from None
        if (not isinstance(result, dict) or result.get("public_id") != public_id or result.get("existing")
                or result.get("type") != "authenticated" or result.get("resource_type") != "image"
                or result.get("format") not in FORMATS):
            raise PrivateImageUnavailable()
        return f"{PREFIX}{public_id}.{result['format']}"

    def url(self, name):
        raise ValueError("Private images require an authenticated delivery endpoint.")

    def exists(self, name):
        return bool(private_identity(name, self.namespace)) or self.local.exists(name)

    def path(self, name):
        raise NotImplementedError("Private images have no public path.")

    def _open(self, name, mode="rb"):
        if mode not in ("r", "rb") or not valid_local_name(name, self.namespace):
            raise FileNotFoundError("Private image unavailable.")
        return self.local.open(name, mode)

    def delete(self, name):
        if private_identity(name, self.namespace):
            transaction.on_commit(lambda: delete_private_asset(name), robust=True)
        # Retain legacy local files for controlled cleanup after rollout.


def delete_private_asset(name):
    from accounts.models import User
    from orders.models import ReturnImage
    identity = private_identity(name)
    if not identity or not settings.CLOUDINARY_PRIVATE_MEDIA_ENABLED:
        return
    if User.objects.filter(profile_photo=name).exists() or ReturnImage.objects.filter(image=name).exists():
        return
    try:
        result = cloudinary.uploader.destroy(identity[0], resource_type="image", type="authenticated",
                                             invalidate=True, timeout=20)
        if result.get("result") not in ("ok", "not found"):
            raise ValueError("Unexpected response.")
    except Exception as exc:
        logger.error("Private image cleanup requires reconciliation (%s).", type(exc).__name__)


def is_private_admin(user):
    return bool(user.is_authenticated and user.is_active and not user.is_blocked
                and (user.is_admin or user.is_superuser))


def private_image_response(field, namespace):
    """Call only after object authorization. Never return a provider URL."""
    name = field.name if field else None
    identity = private_identity(name, namespace)
    if identity:
        try:
            import requests
            public_id, fmt = identity
            url, _ = cloudinary_url(public_id, resource_type="image", type="authenticated",
                                    format=fmt, sign_url=True, secure=True)
            if urlsplit(url).scheme != "https":
                raise ValueError("Secure delivery is required.")
            with requests.get(url, stream=True, timeout=15, allow_redirects=False) as upstream:
                if upstream.status_code != 200:
                    raise ValueError("Provider rejected image retrieval.")
                data = bytearray()
                for chunk in upstream.iter_content(64 * 1024):
                    data.extend(chunk)
                    if len(data) > MAX_BYTES:
                        raise ValueError("Image exceeds size limit.")
            file = BytesIO(data)
            content_type = FORMATS[fmt]
        except Exception:
            raise PrivateImageUnavailable() from None
    else:
        if not valid_local_name(name, namespace):
            raise Http404
        try:
            file = field.storage.open(name, "rb")
        except (FileNotFoundError, OSError, ValueError):
            raise Http404 from None
        ext = name.rsplit(".", 1)[-1].lower()
        content_type = {"jpg": "image/jpeg", "jpeg": "image/jpeg", "png": "image/png",
                        "webp": "image/webp"}.get(ext)
        if not content_type:
            file.close()
            raise Http404
    response = FileResponse(file, content_type=content_type)
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["Pragma"] = "no-cache"
    response["Vary"] = "Authorization"
    response["X-Content-Type-Options"] = "nosniff"
    return response
